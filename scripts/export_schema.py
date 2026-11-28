import json

from vesper.protocol import Command, Event

schema = {"event": Event.model_json_schema(), "command": Command.model_json_schema()}
with open("docs/protocol.schema.json", "w", encoding="utf-8") as f:
    f.write(json.dumps(schema, indent=2))
