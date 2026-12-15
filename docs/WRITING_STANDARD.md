# Writing standard: ASD-STE100 Simplified Technical English

Operator rule, 2026-12-15. This standard applies to all text that this platform and its agents write:

- every response from an agent to the operator
- every explainer (all audiences and all series)
- the glossary (`docs/glossary.yaml` and the files made from it)
- every pamphlet
- relay headers, handoff notes, board posts and documentation

The reference is ASD-STE100, Simplified Technical English, Issue 9 (ASD, the AeroSpace, Security and Defence
Industries Association of Europe). STE has two parts: writing rules and a dictionary of approved words. This file
gives the writing rules as we apply them. It does not copy the dictionary.

## The rules we apply

### Words

1. Use simple, common words. Use one word for one meaning, and use that word each time.
2. Use technical names and technical verbs from our field (for example "flight plan", "ground stop", "relay").
   Define each technical name in the glossary.
3. Use the same name for the same thing in all text. Do not use a synonym to give variety.
4. Do not use slang, idioms or jokes. Do not use words that have two meanings in the same context.
5. Do not use "via", "e.g.", "i.e.", "etc.", "utilize" or "in order to". Write "through", "for example",
   "that is", the full list, "use" and "to".

### Noun clusters

6. Do not put more than three nouns together. Break a longer cluster with "of", "for" or "in".

### Verbs

7. Use the simple tenses: present, past and future.
8. Use the active voice. Use the passive voice only when you do not know who or what does the action.
9. Do not use a verb in the "-ing" form, except in a technical name (for example "landing gear").

### Sentences

10. Write one topic in each sentence.
11. Write a sentence that gives information (descriptive) with a maximum of 25 words.
12. Write an instruction (procedural) with a maximum of 20 words. Write one instruction in each sentence,
    except for two actions that occur at the same time.
13. Write an instruction in the imperative ("Run the relay.").
14. Do not use semicolons. Make two sentences.
15. Keep the articles ("the", "a") and the small words. Do not use a telegraphic style.

### Paragraphs and lists

16. Write one topic in each paragraph. A paragraph has a maximum of six sentences.
17. Use a vertical list for a sequence of steps or for three or more items.

### Safety instructions

18. Start a warning or a caution with a clear, simple instruction. Then give the reason.

## What a machine checks

`tests/docs/test_glossary_ste.py` checks the glossary for the rules that a machine can measure: sentence length
(rule 11), semicolons (rule 14) and the words in rule 5. A person checks the other rules.

## Limits

- The approved-word list of the STE dictionary is not in this repository. Word choice follows rules 1 to 5, not a
  check against the dictionary. A copy of Issue 9 is available from ASD on request.
- Quoted text, code, commands, file paths, identifiers and names of standards stay as they are.
