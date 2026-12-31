# What a chat adds to a question

Approved on 2026-12-31.

## Problem

After a list as a table, "what did the other team order, same format please" was answered as if nothing had been said
before. Sauron asked a model one thing about each message: is it new, or a follow-up? A message judged new lost the
whole conversation. The judgment wasn't stable either: the same message was judged differently in different runs.

Also lost: a wish meant for all answers ("always in German"), what a person said about their site, and everything
older than the last eight messages.

## What changed

1. **No more "new or follow-up".** For each message in a running chat, a model writes a note with three parts:

   | Part | Example | Used for |
   |---|---|---|
   | What to look up | "Which printers did the Oslo office order? List by model and price" | Searching, then writing |
   | How the answer should look | "A table with the columns Model, Price" | Writing |
   | What the person said about their situation | "Works at the Oslo office, version 4.2" | Writing |

   A search never sees the other two parts, so an earlier subject can't get mixed into it.
2. **The writing step has a safety net.** It also gets the person's own words, and the column headings of the earlier table,
   copied by code. A weak note then doesn't lose everything.
3. **Earlier answers are never evidence.** They only tell what a message means. A version or number in the
   person's situation that they never wrote themselves is dropped with that part.
4. **All of the person's messages count**, up to 16,000 characters. Of the answers, the last is read almost whole, the one
   before in part, and two older ones by their beginning. The choice of a document's edition still uses only the last eight
   messages: it can leave documents out, which a version mentioned in passing long ago must not do.
5. **"Understood as: ..."** appears in Open WebUI's thinking section whenever the note says more than the message did.

## If the note can't be made

The message is searched as typed, together with the earlier questions, as before. The thinking section says so.
Messages of more than 1,000 characters are handled that way on purpose: pasted output can't be repeated reliably.

## Considered and left out

- **Extend the instruction with more kinds of follow-up.** One wrong yes or no would still lose everything.
- **Give the writing step the whole conversation.** Earlier answers would become an unchecked source, and their
  source numbers would clash with the new ones.
