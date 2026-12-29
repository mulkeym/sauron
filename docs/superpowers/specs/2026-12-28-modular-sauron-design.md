# A small core with add-ons

Draft for approval, 2026-12-28.

## Why

Some organizations scan and approve every library they install. Sauron is one image that holds
everything: 247 Python packages, 2.7 GB of libraries and about 6.6 GB of model files. A security
update to one library means rebuilding, scanning and approving all of it, and an organization that
already runs its own embedding service still has to install ours.

Goals:

- An organization installs only the parts it needs.
- A security update to one part rebuilds and rescans only that part.
- Outside services and our own add-ons connect in the same way.
- Answers are as good as before, and nothing goes missing quietly.

Not goals: running the chat model (Sauron has always called one), splitting search, answers and
admin into services, or supporting every vendor's API.

It has failed if someone gets a weaker answer or a half-read document without being told.

## What needs what today

| Feature | Brings in | Outside service possible today |
|---|---|---|
| Embeddings | PyTorch, transformers | Yes, but without an API key |
| Reranking (two small models) | PyTorch, transformers | No |
| Scanned PDF pages | PyTorch, unstructured, spaCy, ONNX, OpenCV | No |
| Visio and EMF pictures | Inkscape and libvisio, built from source | No |

Removing only the embedding and reranking libraries drops 7 packages, because scanned pages need
PyTorch as well. Removing all three drops 73 packages and leaves about 0.9 GB of libraries.

Four things go wrong quietly today:

- Without the reranker, search falls back to a weaker order. Only the log says so.
- A scanned page that can't be read is skipped. Only the log says so.
- If the embedding service can't be reached when the search index is first created, the index gets
  a guessed vector size. If someone changes to another model with the same vector size, search
  keeps running and returns poor results.
- Some models expect a prefix such as "search_query:" before each text. Sauron chooses it, and the
  longest text the model accepts, from the model's name. If an outside service uses another name for
  the same model, search gets weaker.

## Approaches

1. **One image in two sizes.** Least work, but the full size stays one block to scan and approve.
2. **A small core plus add-on containers.** Each part has its own libraries, scan report and
   version. There are more containers to run, and their connections need securing. **Chosen.**
3. **Separate services for uploads, search, answers and admin.** Most work. The parts share the same
   database files, and the security gain is small.

## The parts

| Part | Holds | Needed by |
|---|---|---|
| **sauron** (core) | Search, answers, access, admin pages, digital PDF, Office and Visio text, OCR of pictures (Tesseract) | Everyone |
| **sauron-models** | Everything that needs PyTorch: embeddings, reranking, scanned PDF pages (with its own Tesseract) | Those without their own embedding or reranking service, or with scanned PDFs |
| **sauron-drawings** | Inkscape and libvisio, no PyTorch | Those with Visio or EMF drawings |

Scanned pages belong with the models, not with the drawings. Otherwise anyone who needs Visio
pictures would have to install PyTorch.

Without **sauron-drawings**, Visio text and connections are still read and can be searched. Only the
pictures are missing.

The knowledge graph and the web crawler stay in the core for now.

## How the core connects

Each of the four features has an address, an API key and an on/off choice on the settings page. The
address can be an outside service or an add-on.

| Feature | Request |
|---|---|
| Embeddings | `POST {address}/embeddings`, the OpenAI form Sauron uses already |
| Reranking | `POST {address}/rerank` with `model`, `query`, `documents`, `top_n`; the answer has `results` with `index` and `relevance_score` |
| Scanned page | `POST {address}/pages`: a one-page PDF, or a PDF the normal reader can't open, in; text blocks and tables out |
| Drawing | `POST {address}/drawings`: one Visio or EMF file in; one picture per page, with notes on what couldn't be drawn, out |

- API keys are stored and hidden like the chat model's key. Certificates follow the existing trust
  settings.
- The prefixes and the longest text are settings, filled in from the model's name and shown on the
  page. The test button checks them, the vector size and the key.
- Drawings are only converted in the add-on. Describing them with the chat model stays in the core,
  so an add-on never calls another service. The add-on is built from the same Visio code in this
  repository, not from a copy.
- Both rerank steps, in search and on the final list, use the same connection.
- The add-ons also answer `GET /health` with their version and the models they have loaded. The core
  says so when an add-on is too old.

## Rules

**Nothing goes missing quietly.**

- The settings page shows for each feature: working, switched off, or not reachable, and since when.
- Switching reranking off is the admin's choice. If reranking is on but fails, the answer says that
  its sources could not be ranked.
- If embeddings fail, a question gets a clear message, not an answer from half a search. Uploads
  wait and continue when the service is back.
- A document with pages or drawings that weren't read is marked in the document list, with the page
  numbers. An answer that uses it says so. One click reads the missing parts once the add-on is there.
- Text that is too long for the embedding model is never cut without a note on the document.

**The search index knows its model.** Sauron stores the model's name, its vector size and the vector
of one fixed sentence. It compares them at startup and before each upload. If they differ, it stops
using the index and says that the documents have to be processed again. An existing index gets this
record at the first start after the upgrade, from the model that is in use then. Sauron never mixes
two models, and never creates an index with a guessed size.

**The add-ons know nothing.** They see one file or a few texts at a time, never names, groups or the
database. They keep nothing after answering, run without root on a read-only disk, need no internet
access, and refuse requests without the key. They don't start without a key, and the Compose file and
Helm chart don't open them to the network.

**Document text goes only where the admin sends it.** The settings page shows every address that
receives it.

## Versions and updates

- Every part has its own folder, its own list of exact library versions with checksums, its own
  version number and its own scan reports and library inventory (SBOM). Tools built from source are
  added to the inventory by hand, since scanners don't find them.
- Images are built only from those lists. A change to one part builds, tests and scans only that part.
- A weekly job proposes library updates as a pull request for each part.
- A core release says which add-on versions it works with. An add-on can be updated without the core.
- The core's build fails if PyTorch, transformers, unstructured, spaCy, ONNX, OpenCV, Inkscape or
  libvisio is in it.

The default embedding model comes with its own program code, which transformers runs. That code is
stored in the image with a fixed version and listed in the inventory. Anyone who may not run it uses
an outside service.

## Existing installs

The Compose file and the Helm chart include both add-ons by default, so an upgrade keeps every
feature. The models stay the same, so documents don't have to be processed again. Someone who runs
only the core image has to add the add-ons or outside services. Until then, Sauron says what is
missing and doesn't answer from half a search.

An organization that switches to its own embedding model has to process its documents once more. It
is best to choose the model before loading a large library.

## Steps

Each step is its own pull request and useful by itself.

1. **Exact versions.** Exact library versions for today's image, an inventory, and the weekly update
   job. Test tools leave the image, and so do model files in formats that are never loaded.
2. **Connections.** API key for embeddings, outside reranking, the index check, and everything under
   "Nothing goes missing quietly". The image still holds the local models.
3. **sauron-models.** Embeddings, reranking and scanned pages move out. The core loses PyTorch.
4. **sauron-drawings.** Inkscape and libvisio move out.

Maybe later: reading scanned pages with a chat model that accepts images. First both ways have to be
compared on real scans, because a misread number is a wrong answer.

## How we know it works

- With the add-ons, the same questions on the same documents find the same passages in the same
  order as before the split.
- Each feature is tested when it is missing, slow, stopped halfway, given a wrong key, and answered
  by a different model.
- A scanned PDF and a Visio file loaded without the add-ons are marked, and the marks disappear after
  the add-ons are installed and the missing parts are read.
- Both scanners pass on every image, and the core's inventory shows none of the libraries above.
- Before we recommend running without a reranker, we measure how many answers get worse on real
  questions from engineers.
