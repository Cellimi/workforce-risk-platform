"""The misconduct classifier (the owner's machine learning spec of 2027-01-01, component 1).

It reads what a discipline record says in words (the charge, a case note, a decision
letter) and proposes one of the twelve misconduct categories, a subtype, a score and the
words it relied on. **It never decides.** A person approves or corrects every proposed code,
until a category has earned the right to skip review for that client, and three categories
never do. Only the approved code enters the discipline record and so the cost baseline.

In the order a record meets them:

* `text.py`: the words, from a column, a Word file or a text PDF. A scan goes to a person.
* `letter_facts.py`: what a letter states (charge, dates, penalty, days), each beside the
  words it was read from.
* `intake.py`: which records the classifier reads (words, and a code the mapping does not
  give) and what proposes for them.
* `rules.py`: the keyword rules, the first proposer and the baseline to beat.
* `model.py`: a model trained on the client's own coded records, used only once it has
  beaten the rules on records it did not see (`evaluate.py`).
* `review.py`: the queue, the decisions kept in the engagement's folder, and the
  auto-accept bar.

Nothing here leaves the installation, and nothing here scores a person.
"""
