# Models for finding passages

Two models find the right passages for a question, besides the one that writes the answers:

| Model | What it does | In Sauron |
|---|---|---|
| Embedding model | turns text into numbers, so passages can be found by their meaning | `nomic-ai/nomic-embed-text-v1`, on the processor |
| Reranker | puts the passages found in order by how well they fit the question | `cross-encoder/ms-marco-MiniLM-L-6-v2`, on the processor |

Both are part of Sauron and are used unless you change it. Each can run on another server instead, for example
because your organization already has one, or because a larger model on a graphics card is faster. You choose
that under **Settings → Models**, for each model on its own.

A server for the embedding model gets the text of all documents and questions. A server for the reranker gets
each question and the passages found for it.

## Embedding model

The server needs an OpenAI-compatible interface: `POST {address}/embeddings`.

1. Under **Embedding model**, choose **On another server**. Enter the address and, if the server asks for one, the
   key. **List its models** shows what it offers.
2. **Test the model** sends one short question.
3. Save. Sauron tries the model first and saves nothing if it doesn't work.

Sauron doesn't have to be restarted. Files that are being read and questions that are being answered are finished with
the earlier model first. Then Sauron notices that its index belongs to another model. It computes the vectors of all
passages and of the knowledge graph again, from the text it has stored. No file is read or uploaded again, and no picture is
described again. The page shows how far it is. Until then, questions get a message with the progress, and uploads
wait. The old index stays as it is until the new one is complete, so an interruption does no harm. If you save yet
another model meanwhile, or the earlier one again, Sauron changes to that.

Sauron checks the index at every start and after every change: it computes the vectors of a few stored passages again
and compares them. So it also notices if another model now answers under the same name.

If the service doesn't answer later on, questions get a clear message and uploads wait. There is no replacement,
because the vectors of two models can't be compared.

**Text in front of questions and passages.** Many embedding models expect a word such as `query: ` or `passage: `
in front of a text. Sauron knows this for Nomic, E5 and Nemotron models, by the model's name. For others, look
at the model's description and enter it under **For models Sauron doesn't know**. The same goes for the longest text
that the model takes.

## Reranker

The server needs `POST {address}/rerank` with `model`, `query`, `documents` and `top_n`, as vLLM, Jina and Cohere have it.

1. Under **Reranker**, choose **On another server**, and enter the address, the key if needed, and the model.
2. **Test the reranker** sends a question with a right and a wrong passage, and checks which one comes first.
3. Save. It counts from the next question, without a restart.

If the server doesn't answer, Sauron uses its own reranker for a minute and then tries again. The answer and the
overview page say so. Pictures and table rows are always matched with the built-in reranker, because that needs
scores with a fixed meaning.

## Example: NVIDIA Nemotron on vLLM

Both models have a billion parameters. Together they need about 8 GB on a graphics card.

```bash
docker run -d --gpus all -p 8018:8000 -v /models/nemotron-3.5-embed-1b:/model:ro vllm/vllm-openai:v0.29.0 \
  --model /model --served-model-name nemotron-embed-1b --runner pooling --dtype bfloat16 --max-model-len 8192 \
  --gpu-memory-utilization 0.22 --chat-template /model/chat_template.jinja --chat-template-content-format openai \
  --pooler-config '{"seq_pooling_type":"MEAN","use_activation":true}'
```

```bash
docker run -d --gpus all -p 8019:8000 -v /models/nemotron-3.5-rerank-1b:/model:ro vllm/vllm-openai:v0.29.0 \
  --model /model --served-model-name nemotron-rerank-1b --runner pooling --dtype bfloat16 --max-model-len 8192 \
  --gpu-memory-utilization 0.22 --chat-template /model/chat_template.jinja --chat-template-content-format openai \
  --pooler-config '{"seq_pooling_type":"MEAN","use_activation":false}'
```

These commands ask for no key, so everybody who reaches the ports can use the models. Add `--api-key` if that matters
in your network. The addresses for Sauron are then `http://your-server:8018/v1` and `http://your-server:8019/v1`.

## Settings

| Setting | Default | |
|---|---|---|
| `embedding_mode` | `local` | `api` for another server. |
| `embedding_api_url`, `embedding_model_name`, `embedding_api_key` | | |
| `embedding_query_prefix`, `embedding_passage_prefix`, `embedding_max_chars` | by the model's name | |
| `rerank_mode` | `local` | `api` for another server |
| `rerank_api_url`, `rerank_api_model`, `rerank_api_key` | | |
| `search_time_limit_seconds` | 900 | How long a question may search. 0 sets no limit. See [what can limit an answer](answer-limits.md) |

All of them can also be set as environment variables, in capital letters. With Docker
Compose, only the ones listed in `docker-compose.yml` are passed on. What was saved in the control panel comes first.
