import torch
import torch.nn as nn
import torch.autograd as autograd
from torch.autograd import Variable
from torch.nn.parameter import Parameter
import torch.nn.functional as F
from torch.utils.checkpoint import checkpoint
from torch.distributions import Normal
import math
import numpy as np

from scip_imports import SCIP_RESULT, scip, scip_core

from beam_search import (
    Beam,
    gather_beam_embeddings,
    probabilities_to_log_probs,
    reorder_beam_tensor,
)
from utils import cut_feature_generator
from logger import logger
from global_const import GENERIC_ADVANCED_CUT_FEATURE_DIM

LOG_STD_MAX = 2
LOG_STD_MIN = -20
CutselBase = getattr(scip, "Cutsel", getattr(scip_core, "Cutsel", object))


class StructureAwareInputAdapter(nn.Module):
    def __init__(self, input_dim, generic_dim=GENERIC_ADVANCED_CUT_FEATURE_DIM):
        super(StructureAwareInputAdapter, self).__init__()
        self.input_dim = input_dim
        self.generic_dim = min(generic_dim, input_dim)
        self.structure_dim = max(0, input_dim - self.generic_dim)
        self.norm = nn.LayerNorm(input_dim)

        if self.structure_dim > 0:
            self.generic_proj = nn.Linear(self.generic_dim, self.generic_dim)
            self.structure_proj = nn.Linear(self.structure_dim, self.structure_dim)
            self.gate = nn.Sequential(
                nn.Linear(input_dim, input_dim),
                nn.Sigmoid()
            )
        else:
            self.generic_proj = None
            self.structure_proj = None
            self.gate = None

    def forward(self, inputs):
        normalized = self.norm(inputs)
        if self.structure_dim <= 0:
            return normalized

        generic_inputs = normalized[..., :self.generic_dim]
        structure_inputs = normalized[..., self.generic_dim:]
        generic_embed = torch.tanh(self.generic_proj(generic_inputs))
        structure_embed = torch.tanh(self.structure_proj(structure_inputs))
        fused = torch.cat((generic_embed, structure_embed), dim=-1)
        gate = self.gate(normalized)
        return gate * fused + (1.0 - gate) * normalized

class Encoder(nn.Module):
    """Maps a graph represented as an input sequence
    to a hidden vector"""
    def __init__(self, input_dim, hidden_dim, use_cuda):
        super(Encoder, self).__init__()
        self.hidden_dim = hidden_dim
        self.lstm = nn.LSTM(input_dim, hidden_dim) # default layers=1
        self.use_cuda = use_cuda
        self.enc_init_hx = nn.Parameter(torch.zeros(hidden_dim),requires_grad=False)
        self.enc_init_cx = nn.Parameter(torch.zeros(hidden_dim),requires_grad=False)

        self.enc_init_state = (self.enc_init_hx, self.enc_init_cx)

    def forward(self, x, hidden):
        output, hidden = self.lstm(x, hidden)
        return output, hidden
    
    def init_hidden(self, hidden_dim):
        """Trainable initial hidden state"""
        enc_init_hx = nn.Parameter(torch.zeros(hidden_dim),requires_grad=False)
        # enc_init_hx = Variable(torch.zeros(hidden_dim), requires_grad=False)
        # if self.use_cuda:
        #     enc_init_hx = enc_init_hx.cuda()

        # enc_init_hx.data.uniform_(-(1. / math.sqrt(hidden_dim)),
        #        1. / math.sqrt(hidden_dim))

        enc_init_cx = nn.Parameter(torch.zeros(hidden_dim),requires_grad=False)
        # enc_init_cx = Variable(torch.zeros(hidden_dim), requires_grad=False)
        # if self.use_cuda:
        #     enc_init_cx = enc_init_cx.cuda()

        #enc_init_cx = nn.Parameter(enc_init_cx)
        # enc_init_cx.data.uniform_(-(1. / math.sqrt(hidden_dim)),
        #        1. / math.sqrt(hidden_dim))
        return (enc_init_hx, enc_init_cx)

class Attention(nn.Module):
    """A generic attention module for a decoder in seq2seq"""
    def __init__(self, dim, use_tanh=False, C=10, use_cuda=True):
        super(Attention, self).__init__()
        self.use_tanh = use_tanh
        self.project_query = nn.Linear(dim, dim)
        self.project_ref = nn.Conv1d(dim, dim, 1, 1) # TODO: check 为何会有卷积
        self.C = C  # tanh exploration
        self.tanh = nn.Tanh()
        
        # v = torch.FloatTensor(dim)
        # if use_cuda:
        #     v = v.cuda()  
        self.v = nn.Parameter(torch.FloatTensor(dim))
        self.v.data.uniform_(-(1. / math.sqrt(dim)) , 1. / math.sqrt(dim))
        
    def encode_ref(self, ref):
        ref = ref.permute(1, 2, 0)
        return self.project_ref(ref)

    def score(self, query, encoded_ref):
        q = self.project_query(query).unsqueeze(2)  # batch x dim x 1
        # batch x 1 x hidden_dim
        v_view = self.v.unsqueeze(0).expand(
                q.size(0), len(self.v)).unsqueeze(1)
        # [batch_size x 1 x hidden_dim] * [batch_size x hidden_dim x sourceL]
        u = torch.bmm(v_view, self.tanh(q + encoded_ref)).squeeze(1)
        if self.use_tanh:
            logits = self.C * self.tanh(u)
        else:
            logits = u
        return logits

    def forward(self, query, ref, *, encoded=False):
        """
        Args: 
            query: is the hidden state of the decoder at the current
                time step. batch x dim
            ref: the set of hidden states from the encoder. 
                sourceL x batch x hidden_dim, or batch x hidden_dim x sourceL when encoded.
        """
        if encoded:
            e = ref
            if query.requires_grad:
                logits = checkpoint(self.score, query, e, use_reentrant=False)
            else:
                logits = self.score(query, e)
        else:
            e = self.encode_ref(ref)
            logits = self.score(query, e)
        return e, logits

# TODO：保留beam search，我们的setting 用不了beam search，还得增加一个模式是sample 的模式 
class Decoder(nn.Module):
    def __init__(self, 
            embedding_dim,
            hidden_dim,
            tanh_exploration,
            use_tanh,
            n_glimpses=1,
            beam_size=0,
            use_cuda=True):
        super(Decoder, self).__init__()
        
        self.embedding_dim = embedding_dim
        self.hidden_dim = hidden_dim
        self.n_glimpses = n_glimpses
        self.beam_size = beam_size
        self.use_cuda = use_cuda

        self.input_weights = nn.Linear(embedding_dim, 4 * hidden_dim)
        self.hidden_weights = nn.Linear(hidden_dim, 4 * hidden_dim)

        self.pointer = Attention(hidden_dim, use_tanh=use_tanh, C=tanh_exploration, use_cuda=self.use_cuda)
        self.glimpse = Attention(hidden_dim, use_tanh=False, use_cuda=self.use_cuda)
        self.sm = nn.Softmax(dim=1)

    def apply_mask_to_logits(self, step, logits, mask, prev_idxs):    
        if mask is None:
            mask = torch.zeros(logits.size(), dtype=torch.bool, device=self.pointer.v.device)
            # if self.use_cuda:
            #     mask = mask.cuda()
    
        maskk = mask.clone()
        # print(f"debug log maskk device: {maskk.device}")

        # to prevent them from being reselected. 
        # Or, allow re-selection and penalize in the objective function
        if prev_idxs is not None:
            # set most recently selected idx values to 1
            maskk[[x for x in range(logits.size(0))],
                    prev_idxs.data] = True
            logits[maskk] = -np.inf
        return logits, maskk

    def logprobs(self, decoder_input, embedded_inputs, hidden, context, max_length, seled_idxes, collect_pointer_probs=False):
        glimpse_ref = self.glimpse.encode_ref(context)
        pointer_ref = self.pointer.encode_ref(context)

        def recurrence(x, hidden, logit_mask, prev_idxs, step):
            
            hx, cx = hidden  # batch_size x hidden_dim
            
            gates = self.input_weights(x) + self.hidden_weights(hx)
            ingate, forgetgate, cellgate, outgate = gates.chunk(4, 1)

            ingate = F.sigmoid(ingate)
            forgetgate = F.sigmoid(forgetgate)
            cellgate = F.tanh(cellgate)
            outgate = F.sigmoid(outgate)

            cy = (forgetgate * cx) + (ingate * cellgate)
            hy = outgate * F.tanh(cy)  # batch_size x hidden_dim
            
            g_l = hy
            for i in range(self.n_glimpses):
                ref, logits = self.glimpse(g_l, glimpse_ref, encoded=True)
                logits, logit_mask = self.apply_mask_to_logits(step, logits, logit_mask, prev_idxs)
                # [batch_size x h_dim x sourceL] * [batch_size x sourceL x 1] = 
                # [batch_size x h_dim x 1]
                g_l = torch.bmm(ref, self.sm(logits).unsqueeze(2)).squeeze(2) 
            _, logits = self.pointer(g_l, pointer_ref, encoded=True) # logits 代表基于context vector 的概率分布
            
            logits, logit_mask = self.apply_mask_to_logits(step, logits, logit_mask, prev_idxs)
            log_probs = F.log_softmax(logits, dim=1)
            probs = log_probs.exp()
            return hy, cy, probs, log_probs, logit_mask
    
        batch_size = context.size(1)
        outputs = [] if collect_pointer_probs else None
        logprob = torch.zeros((batch_size, 1), device=self.pointer.v.device)
        steps = range(max_length)  # or until terminating symbol ?
        idxs = None
        mask = None
       
        for i in steps:
            hx, cx, probs, log_probs, mask = recurrence(decoder_input, hidden, mask, idxs, i)
            hidden = (hx, cx)
            # select the next inputs for the decoder [batch_size x hidden_dim]
            selected_idx = int(seled_idxes[i])
            decoder_input = self.decode_logp(
                embedded_inputs,
                seled_idxes[i]) # 每一次decode 都是随机sample 一个输出
            idxs = torch.tensor([selected_idx], dtype=torch.int64).to(self.pointer.v.device)
            # if self.use_cuda:
            #     idxs = idxs.cuda()
            # use outs to point to next object
            logprob = logprob + log_probs[:, selected_idx:selected_idx+1]
            if collect_pointer_probs:
                outputs.append(probs.detach().cpu())

        return (outputs, logprob), hidden

    def decode_logp(self, embedded_inputs, idxs):
        batch_size = embedded_inputs.size(1)
        # due to race conditions, might need to resample here
        sels = embedded_inputs[idxs, [i for i in range(batch_size)], :] 
        return sels

    def forward(self, decoder_input, embedded_inputs, hidden, context, max_length, decode_type): # TODO: max decode length 以参数传入forward 函数
        """
        Args:
            decoder_input: The initial input to the decoder
                size is [batch_size x embedding_dim]. Trainable parameter.
            embedded_inputs: [sourceL x batch_size x embedding_dim]
            hidden: the prev hidden state, size is [batch_size x hidden_dim]. 
                Initially this is set to (enc_h[-1], enc_c[-1])
            context: encoder outputs, [sourceL x batch_size x hidden_dim] 
        """
        def recurrence(x, hidden, logit_mask, prev_idxs, step):
            
            hx, cx = hidden  # batch_size x hidden_dim
            
            gates = self.input_weights(x) + self.hidden_weights(hx)
            ingate, forgetgate, cellgate, outgate = gates.chunk(4, 1)

            ingate = F.sigmoid(ingate)
            forgetgate = F.sigmoid(forgetgate)
            cellgate = F.tanh(cellgate)
            outgate = F.sigmoid(outgate)

            cy = (forgetgate * cx) + (ingate * cellgate)
            hy = outgate * F.tanh(cy)  # batch_size x hidden_dim
            
            g_l = hy
            for i in range(self.n_glimpses):
                ref, logits = self.glimpse(g_l, context)
                logits, logit_mask = self.apply_mask_to_logits(step, logits, logit_mask, prev_idxs)
                # [batch_size x h_dim x sourceL] * [batch_size x sourceL x 1] = 
                # [batch_size x h_dim x 1]
                g_l = torch.bmm(ref, self.sm(logits).unsqueeze(2)).squeeze(2) 
            _, logits = self.pointer(g_l, context) # logits 代表基于context vector 的概率分布
            
            logits, logit_mask = self.apply_mask_to_logits(step, logits, logit_mask, prev_idxs)
            probs = self.sm(logits)
            return hy, cy, probs, logit_mask
    
        batch_size = context.size(1)
        outputs = []
        selections = []
        steps = range(max_length)  # or until terminating symbol ?
        inps = []
        idxs = None
        mask = None
       
        if decode_type in ["stochastic", "greedy"]:
            for i in steps:
                hx, cx, probs, mask = recurrence(decoder_input, hidden, mask, idxs, i)
                hidden = (hx, cx)
                # select the next inputs for the decoder [batch_size x hidden_dim]
                decoder_input, idxs = self.decode(
                    probs,
                    embedded_inputs,
                    selections,
                    decode_type) # 每一次decode 都是随机sample 一个输出
                inps.append(decoder_input) 
                # use outs to point to next object
                outputs.append(probs)
                selections.append(idxs)
            return (outputs, selections), hidden
        
        elif decode_type == "beam_search":
            beam_size = max(1, min(int(self.beam_size), int(embedded_inputs.size(0))))
            decoder_input = decoder_input.repeat(beam_size, 1)
            context = context.repeat(1, beam_size, 1)
            hidden = (
                hidden[0].repeat(beam_size, 1),
                hidden[1].repeat(beam_size, 1),
            )
            beams = [
                Beam(
                    beam_size,
                    max_length,
                    device=decoder_input.device,
                    dtype=decoder_input.dtype,
                )
                for _ in range(batch_size)
            ]
            probability_history = []

            for i in steps:
                hx, cx, probs, mask = recurrence(decoder_input, hidden, mask, idxs, i)
                probs_by_batch = (
                    probs.reshape(beam_size, batch_size, -1)
                    .transpose(0, 1)
                    .contiguous()
                )
                log_probs_by_batch = probabilities_to_log_probs(probs_by_batch)
                for batch_idx in range(batch_size):
                    beams[batch_idx].advance(log_probs_by_batch[batch_idx])

                parent_rows = torch.stack(
                    [item.get_current_origin() for item in beams],
                    dim=0,
                )
                token_rows = torch.stack(
                    [item.get_current_state() for item in beams],
                    dim=0,
                )
                hidden = (
                    reorder_beam_tensor(hx, parent_rows),
                    reorder_beam_tensor(cx, parent_rows),
                )
                mask = reorder_beam_tensor(mask, parent_rows)
                idxs = token_rows.transpose(0, 1).contiguous().reshape(-1)
                decoder_input = gather_beam_embeddings(embedded_inputs, token_rows)
                probability_history.append(probs_by_batch)
                if all(item.done for item in beams):
                    break

            best = [
                item.get_best_hypothesis(prefer_finished=False)
                for item in beams
            ]
            decoded_steps = len(best[0][0])
            if any(len(item[0]) != decoded_steps for item in best):
                raise RuntimeError("fixed-length beam hypotheses have inconsistent lengths")
            selections = [
                torch.stack([best[b][0][step] for b in range(batch_size)])
                for step in range(decoded_steps)
            ]
            outputs = [
                torch.stack(
                    [
                        probability_history[step][b, best[b][1][step], :]
                        for b in range(batch_size)
                    ],
                    dim=0,
                )
                for step in range(decoded_steps)
            ]
            final_rows = torch.tensor(
                [item[2] for item in best],
                dtype=torch.long,
                device=decoder_input.device,
            )
            batch_offsets = torch.arange(
                batch_size,
                dtype=torch.long,
                device=decoder_input.device,
            )
            final_order = final_rows * batch_size + batch_offsets
            final_hidden = (
                hidden[0].index_select(0, final_order),
                hidden[1].index_select(0, final_order),
            )
            return (outputs, selections), final_hidden

        else:
            # TODO: 实现每轮输出最大概率对应的index
            raise NotImplementedError

    def decode(self, probs, embedded_inputs, selections, decode_type):
        """
        Return the next input for the decoder by selecting the 
        input with sampling

        Args: 
            probs: [batch_size x sourceL]
            embedded_inputs: [sourceL x batch_size x embedding_dim]
            selections: list of all of the previously selected indices during decoding
       Returns:
            Tensor of size [batch_size x sourceL] containing the embeddings
            from the inputs corresponding to the [batch_size] indices
            selected for this iteration of the decoding, as well as the 
            corresponding indicies
        """
        batch_size = probs.size(0)
        # idxs is [batch_size]
        if decode_type == "stochastic":
            idxs = probs.multinomial(num_samples=1).squeeze(1) # TODO: multinomial() 函数添加参数num_samples，应该也是torch 版本的问题
        elif decode_type == "greedy":
            max_probs, idxs = probs.max(1)
        # due to race conditions, might need to resample here
        # TODO: check，这里的mask 操作是O(n) 感觉不够快
        # for old_idxs in selections:
        #     # compare new idxs
        #     # elementwise with the previous idxs. If any matches,
        #     # then need to resample
        #     if old_idxs.eq(idxs).data.any():
        #         print(' [!] resampling due to race condition')
        #         if decode_type == "stochastic":
        #             idxs = probs.multinomial(num_samples=1).squeeze(1) # TODO: multinomial() 函数添加参数num_samples，应该也是torch 版本的问题
        #         elif decode_type == "greedy":
        #             max_probs, idxs = probs.max(1)
        #         break
        assert idxs not in set(selections)

        sels = embedded_inputs[idxs.data, [i for i in range(batch_size)], :] 
        return sels, idxs


class PointerNetwork(nn.Module):
    """The pointer network, which is the core seq2seq 
    model"""
    def __init__(self, 
            embedding_dim,
            hidden_dim,
            n_glimpses, # TODO：这个参数代表什么意思？
            tanh_exploration, # tanh exploration coefficient
            use_tanh,
            beam_size,
            use_cuda):
        super(PointerNetwork, self).__init__()

        self.embedding_dim = embedding_dim
        self.input_adapter = StructureAwareInputAdapter(embedding_dim)
        self.encoder = Encoder(
                embedding_dim,
                hidden_dim,
                use_cuda)

        self.decoder = Decoder(
                embedding_dim,
                hidden_dim,
                tanh_exploration=tanh_exploration,
                use_tanh=use_tanh,
                n_glimpses=n_glimpses,
                beam_size=beam_size,
                use_cuda=use_cuda)

        # Trainable initial hidden states
        # dec_in_0 = torch.FloatTensor(embedding_dim)
        # if use_cuda:
        #     dec_in_0 = dec_in_0.cuda()

        self.decoder_in_0 = nn.Parameter(torch.FloatTensor(embedding_dim))
        self.decoder_in_0.data.uniform_(-(1. / math.sqrt(embedding_dim)),
                1. / math.sqrt(embedding_dim))
            
    def forward(self, inputs, max_decode_len, decode_type):
        """ Propagate inputs through the network
        Args: 
            inputs: [sourceL x batch_size x embedding_dim]
        """

        inputs = self.input_adapter(inputs)

        (encoder_hx, encoder_cx) = self.encoder.enc_init_state
        encoder_hx = encoder_hx.unsqueeze(0).repeat(inputs.size(1), 1).unsqueeze(0)       
        encoder_cx = encoder_cx.unsqueeze(0).repeat(inputs.size(1), 1).unsqueeze(0)       
        
        # encoder forward pass
        enc_h, (enc_h_t, enc_c_t) = self.encoder(inputs, (encoder_hx, encoder_cx))
    
        dec_init_state = (enc_h_t[-1], enc_c_t[-1])
    
        # repeat decoder_in_0 across batch
        decoder_input = self.decoder_in_0.unsqueeze(0).repeat(inputs.size(1), 1)
        (pointer_probs, input_idxs), dec_hidden_t = self.decoder(decoder_input,
                inputs,
                dec_init_state,
                enc_h,
                max_decode_len,
                decode_type)

        return pointer_probs, input_idxs

    def _prob_to_logp(self, prob):
        logprob = 0
        for p in prob:
            logp = torch.log(p)
            logprob += logp
        # TODO: 添加截断过小logprob 的trick 
        # logprob[(logprob < -10000).detach()] = 0.
        
        return logprob

    def logprobs(self, inputs, max_decode_len, seled_idxes, return_pointer_probs=False):
        """ Propagate inputs through the network
        Args: 
            inputs: [sourceL x batch_size x embedding_dim]
        """
        
        inputs = self.input_adapter(inputs)

        (encoder_hx, encoder_cx) = self.encoder.enc_init_state
        encoder_hx = encoder_hx.unsqueeze(0).repeat(inputs.size(1), 1).unsqueeze(0)       
        encoder_cx = encoder_cx.unsqueeze(0).repeat(inputs.size(1), 1).unsqueeze(0)       
        
        # encoder forward pass
        enc_h, (enc_h_t, enc_c_t) = self.encoder(inputs, (encoder_hx, encoder_cx))

        dec_init_state = (enc_h_t[-1], enc_c_t[-1])
    
        # repeat decoder_in_0 across batch
        decoder_input = self.decoder_in_0.unsqueeze(0).repeat(inputs.size(1), 1)

        (pointer_probs, logprob), dec_hidden_t = self.decoder.logprobs(decoder_input,
                inputs,
                dec_init_state,
                enc_h,
                max_decode_len,
                seled_idxes,
                collect_pointer_probs=return_pointer_probs)
        
        return pointer_probs, logprob

class CriticNetwork(nn.Module):
    """Useful as a baseline in REINFORCE updates"""
    def __init__(self,
            embedding_dim,
            hidden_dim,
            n_process_block_iters,
            tanh_exploration,
            use_tanh,
            use_cuda):
        super(CriticNetwork, self).__init__()
        # TODO: check embedding_dim 是否还有必要呢？
        self.hidden_dim = hidden_dim
        self.n_process_block_iters = n_process_block_iters
        self.input_adapter = StructureAwareInputAdapter(embedding_dim)

        self.encoder = Encoder(
                embedding_dim,
                hidden_dim,
                use_cuda)
        
        self.process_block = Attention(hidden_dim,
                use_tanh=use_tanh, C=tanh_exploration, use_cuda=use_cuda)
        self.sm = nn.Softmax(dim=1)
        self.decoder = nn.Sequential(
                nn.Linear(hidden_dim, hidden_dim),
                nn.ReLU(),
                nn.Linear(hidden_dim, 1)
        )

    def forward(self, inputs):
        """
        Args:
            inputs: [embedding_dim x batch_size x sourceL] of embedded inputs
        """
         
        inputs = self.input_adapter(inputs)

        (encoder_hx, encoder_cx) = self.encoder.enc_init_state
        encoder_hx = encoder_hx.unsqueeze(0).repeat(inputs.size(1), 1).unsqueeze(0)
        encoder_cx = encoder_cx.unsqueeze(0).repeat(inputs.size(1), 1).unsqueeze(0)       
        
        # encoder forward pass
        enc_outputs, (enc_h_t, enc_c_t) = self.encoder(inputs, (encoder_hx, encoder_cx))
        
        # grab the hidden state and process it via the process block 
        process_block_state = enc_h_t[-1]
        for i in range(self.n_process_block_iters):
            ref, logits = self.process_block(process_block_state, enc_outputs)
            process_block_state = torch.bmm(ref, self.sm(logits).unsqueeze(2)).squeeze(2)
        # produce the final scalar output
        out = self.decoder(process_block_state)
        return out

class CutsPercentPolicy(nn.Module):
    def __init__(self,
            embedding_dim,
            hidden_dim,
            n_process_block_iters,
            tanh_exploration,
            use_tanh,
            use_cuda):
        super(CutsPercentPolicy, self).__init__()
        self.hidden_dim = hidden_dim
        self.n_process_block_iters = n_process_block_iters
        self.input_adapter = StructureAwareInputAdapter(embedding_dim)

        self.encoder = Encoder(
                embedding_dim,
                hidden_dim,
                use_cuda)
        
        self.process_block = Attention(hidden_dim,
                use_tanh=use_tanh, C=tanh_exploration, use_cuda=use_cuda)
        self.sm = nn.Softmax(dim=1)
        self.decoder = nn.Sequential(
                nn.Linear(hidden_dim, hidden_dim),
                nn.ReLU(),
                nn.Linear(hidden_dim, 2)
        )
        self.use_cuda = use_cuda

    def forward(self, inputs):
        """
        Args:
            inputs: [embedding_dim x batch_size x sourceL] of embedded inputs
        """
         
        inputs = self.input_adapter(inputs)

        (encoder_hx, encoder_cx) = self.encoder.enc_init_state
        encoder_hx = encoder_hx.unsqueeze(0).repeat(inputs.size(1), 1).unsqueeze(0)
        encoder_cx = encoder_cx.unsqueeze(0).repeat(inputs.size(1), 1).unsqueeze(0)       
        
        # encoder forward pass
        enc_outputs, (enc_h_t, enc_c_t) = self.encoder(inputs, (encoder_hx, encoder_cx))
        
        # grab the hidden state and process it via the process block 
        process_block_state = enc_h_t[-1]
        for i in range(self.n_process_block_iters):
            ref, logits = self.process_block(process_block_state, enc_outputs)
            process_block_state = torch.bmm(ref, self.sm(logits).unsqueeze(2)).squeeze(2)
        # produce the final scalar output
        out = self.decoder(process_block_state)
        return out

    def action(self, states, deterministic=False):
        mean, log_std = self.get_mean_std(states)
        std = torch.exp(log_std)
        # normal = Normal(mean, std)
        if deterministic:
            action = mean
        else:
            if self.use_cuda:
                sample = Normal(torch.zeros_like(mean).to(states.device), torch.ones_like(mean).to(states.device)).sample()
            else:
                sample = Normal(torch.zeros_like(mean), torch.ones_like(mean)).sample()
            action = mean + std * sample
        
        tanh_action = torch.tanh(action)

        return tanh_action

    def get_mean_std(self, states):
        out = self.forward(states)
        mean, log_std = torch.chunk(out,2,-1)
        log_std = torch.clamp(log_std, LOG_STD_MIN, LOG_STD_MAX)
        log_std = log_std.expand(mean.shape)

        return mean, log_std

    def log_prob(self, states, action=None, pretanh_action=None):
        if pretanh_action is None:
            assert action is not None
            pretanh_action = torch.log((1+action)/(1-action) +1e-6) / 2
        else:
            assert pretanh_action is not None
            action = torch.tanh(pretanh_action)
        mean, log_std = self.get_mean_std(states)
        std = torch.exp(log_std)
        normal = Normal(mean, std)
        pre_log_prob = normal.log_prob(pretanh_action)
        log_prob = pre_log_prob.sum(-1, keepdim=True) - torch.log(1 - action * action + 1e-6).sum(-1, keepdim=True)
        info = {}
        info['pre_log_prob'] = pre_log_prob
        info['mean'] = mean
        info['std'] = std
        info['entropy'] = normal.entropy()

        return log_prob, info 

class CutSelectAgent(CutselBase):
    def __init__(
        self,
        scip_model,
        pointer_net,
        value_net,
        sel_cuts_percent,
        device,
        decode_type,
        baseline_type
    ):
        super().__init__()
        self.scip_model = scip_model
        self.policy = pointer_net
        self.value = value_net
        self.sel_cuts_percent = sel_cuts_percent
        self.device = device
        self.decode_type = decode_type
        self.baseline_type = baseline_type

        self.data = {}

    def cutselselect(self, cuts, forcedcuts, root, maxnselectedcuts):
        '''first method called in each iteration in the main solving loop. '''
        # this method needs to be implemented by the user
        logger.log(f"forcedcuts length: {len(forcedcuts)}")
        logger.log(f"len cuts: {len(cuts)}")
        num_cuts = len(cuts)
        if num_cuts <= 1:
            return {
                'cuts': cuts, # selected sorted cuts
                'nselectedcuts': 1, # num of selected cuts
                'result': SCIP_RESULT.SUCCESS
            }            
        sel_cuts_num = min(int(num_cuts * self.sel_cuts_percent), int(maxnselectedcuts))
        sel_cuts_num = max(sel_cuts_num, 2)
        cuts_features = cut_feature_generator(self.scip_model, cuts)
        input_cuts = torch.from_numpy(cuts_features).to(self.device)
        input_cuts = input_cuts.reshape(input_cuts.shape[0], 1, input_cuts.shape[1])
        if self.decode_type == 'greedy': # evaluate disable gradient calculation
            with torch.no_grad():
                pointer_probs, input_idxs =  self.policy(input_cuts.float(), sel_cuts_num, self.decode_type) # (list of tensor, list of tensor)
            baseline_value = 0.
        else:
            pointer_probs, input_idxs =  self.policy(input_cuts.float(), sel_cuts_num, self.decode_type) # (list of tensor, list of tensor)
            if self.baseline_type == 'net':
                baseline_value = self.value(input_cuts.float())
            else:
                baseline_value = 0.
        idxes = [input.cpu().detach().item() for input in input_idxs]
        assert len(set(idxes))==len(idxes) # 保证选择的idxes 没有重复的！
        all_idxes = list(range(num_cuts))
        not_sel_idxes = list(set(all_idxes).difference(idxes))
        sorted_cuts = [cuts[idx] for idx in idxes]
        not_sel_cuts = [cuts[n_idx] for n_idx in not_sel_idxes]
        sorted_cuts.extend(not_sel_cuts)
        # debug
        # sorted_cuts = cuts
        self.data = {
            "raw_cuts": cuts_features,
            "len_raw_cuts": num_cuts,
            "selected_idx": idxes,
            "pointer_probs": [prob[:,idx] for prob, idx in zip(pointer_probs, idxes)],
            "raw_seq_pointer_probs": [pointer_prob.cpu().detach() for pointer_prob in pointer_probs],
            "baseline_value": baseline_value
        }

        return {
            'cuts': sorted_cuts, # selected sorted cuts
            'nselectedcuts': sel_cuts_num, # num of selected cuts
            'result': SCIP_RESULT.SUCCESS
        }

    def _get_lp_info(self):
        lp_info = {}
        lp_info['lp_solution_value'] = self.scip_model.getLPObjVal()
        cols = self.scip_model.getLPColsData()
        lp_info['lp_solution_integer_var_value'] = [col.getPrimsol() for col in cols if col.isIntegral()]

        return lp_info

    def get_data(self):
        return self.data

    def free_problem(self):
        # The SCIP model is owned and freed by SCIPCutSelEnv.step().
        self.scip_model = None
    
# test 
if __name__ == "__main__":
    import time
    # from ipdb import set_trace
    # embedding_dim = 13
    # hidden_dim = 128
    # n_process_block_iters = 3
    # tanh_exploration = 10
    # use_tanh = True
    # use_cuda = True
    # cutsel_policy = CutsPercentPolicy(
    #     embedding_dim=embedding_dim,
    #     hidden_dim=hidden_dim,
    #     n_process_block_iters=n_process_block_iters,
    #     tanh_exploration=tanh_exploration,
    #     use_tanh=use_tanh,
    #     use_cuda=use_cuda
    # ).to('cuda:5')

    # input_x = torch.randn((1000, 1, 13)).to('cuda:5')
    # for _ in range(20):
    #     st = time.time()
    #     y = cutsel_policy.action(input_x)
    #     logp, info = cutsel_policy.log_prob(input_x, action=y.detach())
    #     et = time.time() - st
    #     print(f"pred: {y}")
    #     print(f"lop: {logp}")
    #     for k in info.keys():
    #         print(f"{k}: {info[k]}")
    #     print(f"time: {et}")
    embedding_dim = 13
    hidden_dim = 128
    max_decoding_len = 40
    decode_type = 'greedy'
    n_glimpses = 2
    tanh_exploration = 10
    use_tanh = True
    use_cuda = True
    beam_size = 1

    ptr_net = PointerNetwork(
        embedding_dim=embedding_dim,
        hidden_dim=hidden_dim,
        n_glimpses=n_glimpses,
        tanh_exploration=tanh_exploration,
        use_tanh=use_tanh,
        beam_size=beam_size,
        use_cuda=use_cuda
    ).to('cuda:4')

    # (seq_len, batch_size, feature_dim)
    input_x = torch.randn((40, 1, 13)).to('cuda:4')
    for _ in range(10):
        st = time.time()
        with torch.no_grad():
            decode_y = ptr_net(input_x, max_decoding_len,'stochastic')
        et = time.time() - st

        print(f"time: {et}")
