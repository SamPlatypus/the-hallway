---
# A prompt in steps: a language model does one after the other.
#
# Try it: hallway prompt my_tool text="me and him goes to school"
#
# This shows what an app without a model for the steps gets. With a running
# llama-server, add --run to see the answer.
description: Improves a text, after looking for its weak points.
arguments:
  text: The text to improve
---
{% step problems max_tokens=300 %}
List the mistakes and weak points of this text, one in each line:

{{ text|quote }}
{% endstep %}
Improve this text, but do not change what it says:

{{ text|quote }}

These are its weak points:

{{ problems }}

Answer with the improved text only.
