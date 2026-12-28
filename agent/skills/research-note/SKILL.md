---
name: research-note
description: Use when the user wants a web page summarized and saved as a note.
---
1. Call fetch_url on the URL the user gave. If it fails, say so and stop.
2. Write a summary of at most 5 bullet points. Keep numbers and names exact.
3. Use calculator for any arithmetic. Never do the maths yourself.
4. Call write_note with a short lowercase name (letters, digits, - and _ only)
   and the summary as content.
5. Reply with the note name and the bullets.
