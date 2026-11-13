---
name: research-paper-writing
description: Write or rewrite an empirical research paper in the style of StoryScope (Russell et al., COLM 2026). Use when drafting or revising sections of a paper with experiments, tables and a clear research question.
---

# Research paper writing (StoryScope style)

Learned from "StoryScope: Investigating idiosyncrasies in AI fiction" (COLM 2026).
The style is plain, specific and number-driven. Every paragraph makes one claim and backs it.

## 1. Opening
- Start with a concrete, verifiable event that shows the problem is real now, with a number and a citation. Not a general statement about "the field".
- Then name the obvious framing and turn it: "At first glance, this appears to be X. ... That said, ..." The turn is the paper's angle.
- State the hypothesis in one sentence ("We hypothesize that ...") before naming the method.
- Give the headline numbers in the introduction itself, with the comparison that makes them meaningful (93.2% vs 96.0%, "retaining 97%").
- End the introduction with what is released (code, data) and its cost if known.

## 2. Paragraph shape
- Results and analysis paragraphs open with a **bold claim sentence** that states the finding, not the topic.
  Good: "**AI over-explains its themes.**" Bad: "**Thematic analysis.**"
- Method paragraphs open with a **bold noun phrase** naming the step ("**Feature discovery.**"), then say what is done, with what, and why.
- After the claim: numbers in parentheses, paired as "(69% vs. 46%)". Then one concrete, everyday example that makes the number visible ("a human mystery might open at the funeral ...").
- Close with one sentence of interpretation. Do not stack interpretations.

## 3. Numbers
- Nearly every claim carries a number: counts, percentages, deltas, CIs or std.
- Prefer comparisons to absolute values. Say the baseline every time.
- Report exact sizes of data and splits (stories, prompts, items, runs).
- Put secondary details (hyperparameters, thresholds, cost, refusals) in footnotes or the appendix, not the main line.

## 4. Structure
- Subsection titles can be the research question itself ("Do narrative features still work after stylistic changes?").
- Each experiment: why we ask it, how we test it (one paragraph), what we find (bold-claim paragraphs).
- Baselines are introduced with what they establish ("These baselines establish an upper bound ...").
- Every design choice gets a one-clause reason ("kept small because this stage uses ... ; 600 stories balance diversity against cost").
- Ablations answer "is each part needed?" and are reported as deltas.

## 5. Honesty
- State limits inside the results where they apply, not only in a limitations section ("all distributions overlap substantially").
- Separate what the data shows from what it suggests: "Our results suggest ...".
- Report negative or null findings plainly (topic: "We find no significant differences: H=4.69, p=0.46").
- Disclose AI use in a short, factual statement.

## 6. Sentences and words
- Active voice, "we" for the authors. One idea per sentence. Vary length.
- Plain words. Name the mechanism. Avoid filler and inflated adjectives.
- Define a term once, then use it consistently ("sources", "narrative features").
- Use a colon to introduce an elaboration instead of a dash.
- Conclusion: restate the question, the two or three headline numbers, what they mean, and one forward-looking sentence. No new results.

## Checklist before finishing a section
- Does each paragraph start with its claim?
- Does each claim have a number and a comparison?
- Is there at least one concrete example per finding?
- Is every design choice justified in a clause?
- Are the limits stated where the result is stated?
