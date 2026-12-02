# Technical report

LaTeX source of the Project 26 technical report (IEEE conference layout, target 6-10 pages).

## Build

Locally (Fedora):

```bash
sudo dnf install -y latexmk texlive-collection-latexrecommended texlive-collection-pictures \
    texlive-collection-fontsrecommended texlive-ieeetran
cd report
latexmk main.tex                            # -> build/main.pdf
latexmk figures/topology-standalone.tex     # -> build/topology-standalone.pdf (diagram deliverable)
```

On Overleaf: zip the `report/` folder, upload it as a new project, and set `main.tex` as the main file.

## Layout

| Path | Contents |
|---|---|
| `main.tex` | Preamble, title, authors; includes the sections in order |
| `sections/00-abstract.tex` ... `09-conclusion.tex` | One file per section, so several people can edit at once |
| `figures/*.pdf` | Plots copied from `results/analysis/plots/` (regenerate with `python3 scripts/analyze.py`, then copy) |
| `figures/topology.tex` | TikZ topology diagram (used in the report and in the standalone diagram) |
| `figures/evidence/` | Annotated Wireshark screenshots (PNG) |
| `references.bib` | Bibliography (IEEEtran style) |

## Rules for editing

- Every number in the text must come from `results/analysis/` (report.md, runs.csv, aggregate.csv) or a run's own files. If you change the analysis, update the text.
- Open items are marked `\TODO{...}` and print in red. Before submitting: `grep -rn '\\TODO' report/` must print nothing.
