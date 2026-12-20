# Synthetic Examples

- `truncated_llm_output.txt`: Synthetic truncated LLM output combining conversational prose, an unclosed ```` ```json ```` Markdown fence, a `//` comment, a Python `True` literal, a trailing comma, an unterminated string, and unclosed nested object/array/object containers.
- `valid_payload.json`: Strictly valid RFC 8259 JSON payload usable with `json-trunc-heal heal examples/valid_payload.json --check --format table` (exits `0` with `0` repairs).
- `demo.gif`: 10-second animated terminal demo rendered from verbatim `json-trunc-heal heal examples/truncated_llm_output.txt --format table` and `--compact` runs.
