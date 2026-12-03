# Course guidelines (verbatim from the user, CSE2_G15)

Write the project report as a research paper in LaTeX on Overleaf. Add the Overleaf project link after the Index Terms section.

## Format
- Single column, A4, 1-inch margins, Times 12 pt. Two-column not accepted.
- LaTeX on Overleaf only.
- Fully justified. Sections run on continuously; do not start any section on a new page.
- Length 4,500–5,500 words, excluding references.
- Figures must be clear and readable. No screenshots.
- References 15–25, IEEE style, in a .bib file.
- Similarity at most 10%, AI-generated content at most 10% (excluding references).
- Git repository link in the paper.
- Preamble (must start from this; no \raggedright; never \newpage or \clearpage before a \section):
```
\documentclass[12pt,onecolumn,draftclsnofoot]{IEEEtran}
\usepackage[a4paper,margin=1in]{geometry}
\usepackage{times,graphicx,amsmath,booktabs,cite,url}
\usepackage[ruled,linesnumbered]{algorithm2e}
\begin{document}
\title{Your Paper Title}
\author{Group XX: Name1 (Roll No.), Name2 (Roll No.), Name3 (Roll No.), Naveen Singh/Kiran Khatter\\
School of Engineering \& Technology, BML Munjal University}
\maketitle
\begin{abstract} ... \end{abstract}
\begin{IEEEkeywords} ... \end{IEEEkeywords}
\noindent\textbf{Overleaf Project Link:} \url{https://www.overleaf.com/project/...}
\section{Introduction} ...
\bibliographystyle{IEEEtran}
\bibliography{references}
\end{document}
```

## Structure (stay within ±10% of each word count)
- Title ≤ 15 words: method + problem + context.
- Abstract 200–250: problem, gap, method, evaluation, main result with a number, significance.
- Index Terms 4–6, specific, alphabetical.
- I. Introduction 600–800, four to five paragraphs: context (why it matters now, 2–3 citations); problem; gap (with citations); 1–2 research questions ("RQ1: Does [method] improve [metric] compared with [approach]?"); 3–4 concrete contributions as bullets, each something the paper shows; one closing sentence on organisation. Introduction only motivates; literature goes in Related Work, technical detail in Methodology.
- II. Related Work 700–900: 10–15 papers grouped by theme, critically compared; comparison table of 6–10 key papers on problem, method, dataset, metrics, key results, limitations, relevance; the research gap.
- III. Background / Problem Formulation 300–500: key concepts briefly; terms and notation (notation table if many symbols); formal problem: input, output, assumptions, constraints, out of scope.
- IV. Proposed Methodology 900–1,200: rebuildable. Architecture figure; workflow figure; pseudocode algorithm with input, output, numbered steps; numbered equations with every symbol defined; reason for each design choice over alternatives.
- V. Experimental Setup 400–600: dataset/test environment (source, size, preparation, split); tools and versions (language, libraries, hardware/platform); baselines; metrics with a one-line reason each; parameter table with every setting (configs, number of runs, random seeds).
- VI. Results and Analysis 800–1,000: in RQ order; results table vs baselines on every metric, best in bold; result figures (comparison graphs, trends with a varying parameter, or error analysis); ≥3 runs, mean ± std; at least one ablation. For every table and figure: what it shows, comparison with baseline, why the result occurs.
- VII. Discussion 300–500: interpret, do not repeat; practical meaning; why better/worse in specific cases; honest limitations; threats to validity; ethics.
- VIII. Conclusion and Future Work 200–300: answer each RQ in one sentence, restate main result with its number, 2–3 specific future directions.
- References 15–25, IEEE style, every entry cited and verified.

## Figures and tables
- Figure caption below the figure; table caption above the table.
- Number Fig. 1, Fig. 2 ... and Table I, Table II ... in order of first mention.
- Every figure and table referred to by number and explained in 2–3 sentences ("Fig. 3 illustrates ...", "It can be observed from Table II that ..."). Never "the figure below".
- No screenshots. Redraw diagrams (TikZ) and plot graphs from data.
- Plots vector or ≥300 dpi, with labelled axes, units and legends.
