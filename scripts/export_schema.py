import json
from pydantic import TypeAdapter
from vesper.protocol import Event, Command

schema = {"event": Event.model_json_schema(), "command": Command.model_json_schema()}
open("docs/protocol.schema.json", "w").write(json.dumps(schema, indent=2))
