"""Story builder: turn groups of records into story candidates for the desk.

A candidate groups two or more records that share a thread (a session, a
committee, a race, a contributor, a topic) when one of three triggers fires:
a change against a baseline, a pattern across N records, or a comparison
across a complete dataset. It carries a proposed series and stage, a one-line
reason it is news, every record with its tier and provenance, and numbers
recomputed from those records.

Candidates are unverified input. They load into the Penfield Desk's Candidates
tab, where the editor promotes, holds or kills them; a promoted candidate is
drafted by the desk's own drafter and then faces the gates and sign-off.
Nothing here publishes, and a single record never becomes a candidate.
"""
