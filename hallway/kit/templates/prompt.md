---
# A prompt: a text with gaps that a person picks from a menu.
#
# Try it: hallway prompt my_tool text="The meeting is on Monday at nine"
description: Explains a text in simple words.
arguments:
  text: The text to explain
  reader:
    description: Who it is for
    default: a beginner
    choices: [a child, a beginner, an expert]
# With "tool: true" in this header, language models can use it by themselves.
---
Explain this text to {{ reader }}, in at most five sentences:

{{ text|quote }}
