# Learning notes

Concepts in my own words, and my answers to the three questions at the end of each part of version 2.

## Part 0 Repo set-up and audit (15 to 30 November 2026)

**1. Why does this project get its own venv? And why could the dev repo's venv not just be reused on this
PC?**

My answer: BEcasue the new project might reuire new packages that might affect the older project and to
prevent version conflicts and it also keeps the requirments.txt. clean , and it also allows us to install test
and delete libraries without risking hte stability of  the original rpoe

Corrected and added after review: the first half is right. A venv gives this project its own packages, so a
version installed for one project cannot break another. The venv does not keep `requirements.txt` clean by
itself, but building a fresh venv from it is how to prove the file is complete: if a package were missing,
the import check or pytest would fail. The second half was missing: a venv cannot be moved to another
machine. Its `pyvenv.cfg` names the exact Python it was made from, and the dev repo's names Python 3.14.3 in
a user folder on the old PC, which does not exist here. Its compiled packages (numpy, onnxruntime, the native
parts of chromadb) were also built for that Python version. So a venv is disposable: the pinned requirements
files are the real record, and the venv is rebuilt from them. Here that was Python 3.13.5, 94 packages and a
clean `pip check`. This is also why `venv/` is never committed.

**2. The dev repo's old index has 170 chunks; today's chunker builds 101. What would go wrong if Part 2 ran
the eval against the old index?**

My answer: It Measures stale chunking logic and it might Breaks ground-truth chunk ID matching also
additionaly it skews context density for the generator it also Triggers embedding or metadata schema
mismatches.

Corrected and added after review: three of the four points are right.
- Stale logic: the old index was built by the earlier chunker, which split on character count and could tear
  a scholarship rule away from the students it applies to. Every score would describe code that is no longer
  used.
- Chunk IDs: an ID such as `58-5` means "record 58, piece 5", so it depends on how the chunker split the
  record. Each eval item names its evidence by these IDs, built from today's chunker. In today's index `58-5`
  is 1,798 characters and starts "Article 3 Scholarships for High School Toppers" (the evidence for item
  T-C1). In the old index `58-5` is 834 characters and starts mid-sentence: "of classes as determined by the
  academic calendar". Hit rate at 4 would be scored against the wrong text.
- Context: smaller pieces mean the top 4 chunks carry less text, so the model can get a rule without its
  conditions.

The fourth point is wrong, and that is the real danger. The old index uses the same model (bge-m3), the same
1,024-number embeddings, the same metadata fields and the same ID pattern, so nothing would raise an error.
The run would finish and print plausible but wrong numbers. That is why `eval/run_eval.py` checks before a
run: it compares every stored chunk with what today's chunker builds and stops with "The index ... is stale"
if any differ, unless `--allow-stale-index` is passed.

**3. An interviewer asks: "Why didn't you push your v2 work to the repo you built with your teammate?" How
would you answer, and how would you explain the two-repo set-up?**

My answer: We wanted to keep the original one intact as History and a memory, only for sentimental value.
Also, the second part is something that I am doing alone.

Corrected and added after review: the second point is the strong one. Keeping v1 intact is right too, but
"sentimental value" undersells it: an interviewer listens for ownership and clear authorship. The team
repository belongs to the teammate's GitHub account, so pushing there changes someone else's project without
asking and mixes solo work into shared history. Version 1 was a joint build (the teammate wrote the first
set-up, the collection script and the first RAG core), so building v2 in my own public repository makes it
clear which commits are mine. Version 1 is not lost: it stays as the tag `v1.0` and a GitHub Release, so
anyone can compare v1 with v2. The team repository also holds internal notes that were never meant to be
public. For a hiring manager: "v1 was a two-person build for the AU IT Department. I published a cleaned
public release under my account, tagged it v1.0 and built v2 on top, so every commit after the tag is my own
work." In a forward-deployed role the same rule applies to a client's code: never push to a repository you
do not own without permission.

