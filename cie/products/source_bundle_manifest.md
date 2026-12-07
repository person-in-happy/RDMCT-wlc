# Historical CIE anonymous source-bundle manifest

This manifest describes the version frozen on 17 August 2026. The [current manuscript index](README.md) lists the latest submission files and their upload roles.

## Main manuscript source

Archive: `CIE_RDMCTHBS_anonymous_source_20260817.zip`
SHA-256: `389188585ED0DD758DA354E680F9A206A726BAE0EB274E8A4889808ACA4F9D2C`

Flat archive contents:

- `manuscript.tex`
- `manuscript.bbl`
- `rdmct_cie_references.bib`
- `Figure_DOE_PDI_effects.png`

The source was copied from `rdmct_cie_analysis_focused.tex`; that file already identifies the author as `Anonymous author(s)`, so the one-line wrapper is not needed inside the archive.

## Supplement source

Archive: `CIE_RDMCTHBS_anonymous_supplement_source_20260817.zip`
SHA-256: `FBB5276FB4C20B9B59CE07339D8E35194F39B7DB1E73082ACEF715B9EC8CABB0`

Flat archive contents:

- `supplement.tex`
- `Figure_S1_DOE_diagnostics.png`

## Independent verification

Each archive was extracted into a new temporary directory. The main archive passed `pdflatex`, `bibtex`, and two final `pdflatex` passes; the supplement passed two `pdflatex` passes. All citations and references resolved, and neither log contained a LaTeX error, undefined citation/reference, or overfull box.

Every packaged member matched its authoritative source by SHA-256. The rebuilt 28-page manuscript and 10-page supplement had exactly the same extracted text as the corresponding frozen PDFs. This verifies source closure and rendered textual content; it does not claim that the PDF binaries are byte-identical, because job names, timestamps, and other compilation metadata may differ.

Source files, figures, rebuilt PDF text, and PDF metadata were scanned for author names, affiliations, e-mail addresses, personal repository links, ORCID identifiers, and local drive paths. No identity leak was found.

## August upload roles

The August release separated the anonymous manuscript and its editable sources from the identified title page. That release also included separate Highlights and a supplementary manuscript.
