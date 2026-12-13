# Sources example

This file shows how the action checks citations whose sources sit at the end
of the document instead of inline: footnotes, reference-style links and a
numbered References list. Pull requests that change it are checked by the
workflow in `.github/workflows/lenz.yml`. One citation below is wrong on
purpose: its source says something else.

The Eiffel Tower was completed in 1889 as the centrepiece of the World's Fair
in Paris [1]. Python was first released in 1995 by Guido van Rossum.[^python]
The elevation of Mount Everest, 8,848.86 metres, was announced jointly by
China and Nepal in 2020 [2].

[^python]: "Python (programming language)", Wikipedia, https://en.wikipedia.org/wiki/Python_(programming_language)

## References

1. "Eiffel Tower", Wikipedia. https://en.wikipedia.org/wiki/Eiffel_Tower
2. "Mount Everest", Wikipedia. https://en.wikipedia.org/wiki/Mount_Everest
