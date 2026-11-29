"""Components of Table 5's matched extended-model ablation."""
from contextlib import contextmanager
from unittest.mock import patch

TABLE5_CASE = "n4_h3"
ARMS = {"no_rerank": "no_rerank", "no_spbs": "full", "hem": "hem_spbs", "scip_default": None}


@contextmanager
def primary_policy(method, telemetry):
    """Change only the CPU cut selector of this isolated worker's primary stage."""
    import component
    selected = ARMS.get(method, "full")
    original = component.policy_on_cpu

    def replacement(model, unused_method, unused_policy, seed, training_seed):
        if selected is None:
            return None, dict(kind="SCIP built-in cut selectors; no learned callbacks")
        policy = component.POLICIES[selected]
        agent, evidence = original(model, policy[0], policy, seed, training_seed)
        telemetry.update(agent=agent, policy=policy[0])
        return agent, evidence

    with patch.object(component, "policy_on_cpu", replacement):
        yield


def run(method, schedule, assignment, spec, deadline, checkpoint=None):
    if method not in ARMS:
        raise ValueError(f"Unknown ablation arm {method}")
    from target_methods import run as run_matched
    return run_matched(method, schedule, assignment, spec, deadline, checkpoint)
