"""The misconduct classifier (the owner's machine learning spec of 2027-01-01, component 1).

It reads what a discipline record says in words (the charge, a case note, a decision
letter) and codes it with one of the twelve misconduct categories, a subtype, a score and
the words it relied on, wherever the client's export gave no standard code. **Its code is
the record's code**, and the action is costed under it at once (the owner's decision of
2027-01-02); text that fits none of the twelve is costed as "Unclassified". A person may
check and correct any code, and a correction wins, but nothing waits for one.

In the order a record meets them:

* `text.py`: the words, from a column, a Word file or a text PDF. A scan is reported, never
  guessed at.
* `letter_facts.py`: what a letter states (charge, dates, penalty, days), each beside the
  words it was read from.
* `intake.py`: which records the classifier reads (words, and a code the mapping does not
  give), what codes them, and Unclassified.
* `rules.py`: the keyword rules, the first proposer and the baseline to beat.
* `model.py`: a model trained on the client's own coded records, used only once it has
  beaten the rules on records it did not see (`evaluate.py`).
* `review.py`: a person's optional checks, kept in the engagement's folder, and how the
  codes held up where someone checked them.

Nothing here leaves the installation, and nothing here scores a person.
"""
