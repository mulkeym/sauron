# Control panel: new look and a dashboard about answers

Approved on 2026-12-30 with the mockup next to this file (`2026-12-30-control-panel-mockup.html`).

## Why

The control panel looks dated next to "My documents", and it doesn't show how well Sauron answers. Administrators want to see how long answers take, how many fail and why.

A refused answer ("I could not find enough usable evidence", "I could not verify the quotations") is stored as a success today, and the time per step is only kept for the Playground. So the numbers have to be recorded first.

## Goals

- One look for every page: the colours, type, left menu and tables of "My documents", in light and dark, from phone to wide screen.
- **Overview** (start page): what Sauron is doing right now, how questions turned out, how long answers take and why they fell short.
- **Questions**: every recorded question with its result, its steps and its sources.
- Every function the pages have today stays.

## Not goals

- A graphics library, a separate frontend or a build step. Pages stay server-rendered (Jinja, htmx), without inline styles.
- Ratings by people (Open WebUI doesn't send them), alerts by mail, export to other monitoring systems.
- The text of answers isn't stored.

## Approaches

1. **New shell, one new stylesheet, pages converted one by one (chosen).** Keeps routes, forms and tests. Every page is touched once.
2. Only a new stylesheet over the old markup. Fast, but 246 inline styles and 111 fixed colours would keep the old look and break dark mode.
3. A separate web app on an API. Free in design, but a second code base to secure and update, for the same pages.

## What is recorded

`query_activity` gets six columns. They stay empty for questions from before.

| Column | Content |
|---|---|
| `result` | `answered`, `gaps`, `no_answer`, `failed`, `asked_back`, `stopped`; an empty string for calls that don't answer a question, such as listing files |
| `reason` | why it isn't simply `answered`, as a short code |
| `steps` | seconds for `searching`, `reading`, `writing`, `checking`; one after another, so they add up to the whole time |
| `sources` | file name and pages of each cited source |
| `notes` | the limitations shown with the answer |
| `pictures` | number of pictures sent |

- **Answered with gaps** means that something of the answer is known to be missing: a quotation left out, documents not read to the end, a long table cut, parts of the question without a search of their own, or a failed search in tables, graph or diagrams.
- Notes that come with about half of all complete answers ("Context budget excluded 12 retrieved passages") are kept as notes and don't count as gaps. Otherwise the number would say nothing.
- **Failed** is an error, or a reply of the model that couldn't be read. **Stopped** (the person closed the chat) isn't a failure.
- Results are decided where the answer is made, not from its text.

## Deleting

Questions, names and sources are deleted after `question_history_days` (default 90, 0 keeps them). This covers `query_activity` and `query_metrics`, at each start and then every hour. What Sauron learned from answers (`query_feedback`, `strategy_memory`) influences searches and is not part of this; the pages say so, and it can be deleted under Maintenance.

## Overview

1. **Right now**, refreshed every 10 seconds: model server, questions being answered, files being read, memory, disk. The model server is asked for its list of models at most every 30 seconds, only while someone looks. A proxy can answer that while the model behind it is off. So after a failed question, the check asks the model itself for one word, until that works again.
2. **Period** (24 hours, 7, 30 or 90 days) and where the question was asked. Both apply to everything below.
3. **Results**: share of questions that got an answer, and the count of each result.
4. **Time to answer**: typical (median) and "9 of 10 are ready by then", counted for answered questions; average time per step; typical time by kind of question.
5. **Every question** as one mark by time and duration, shaped by result. With more than 400 questions: a line and the results per hour, day or week.
6. **Why answers fell short**, with what to do about it. **Not in your documents**: questions without an answer, grouped by their text.
7. **Latest questions.**

Comparisons with the period before are shown only if that period has at least five questions and nothing of it was deleted yet, so by default not for 90 days. Older questions without a recorded result aren't counted as results; the page says how many there are. Their times are used.

Calls of tools that only look something up (search, list files) are listed under Questions as tool calls and never counted as questions.

The pages are rendered on the server. The period and the place are part of the address, so a view can be bookmarked. Scripts draw the chart, show times in the viewer's time zone and load details.

## Constraints

- The repository is public: only made-up names in tests, documentation and the mockup.
- Works without internet, without a proxy in front, and behind one that refuses `DELETE` and bare bodies on public pages. The control panel itself isn't public.
- Colours are checked for colour-blind people, and results also differ in shape and text.
- Question texts, names and file names come from people and are escaped everywhere.
