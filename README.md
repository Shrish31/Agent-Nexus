# Agent Nexus One & Two (AGN#1 / AGN#2)

Windows screen-aware desktop AI assistants powered by the Google Gemini API (`google-genai`).

- **AGN#1 (`main.py`):** Press `Ctrl + Shift + X` to read the question around your cursor and display the answer + explanation in a floating card (`Ctrl + Alt + X` to quit).
- **AGN#2 (`nexus_two.py`):** Desktop Google Lens mode — press `Ctrl + Shift + V` to analyze the full screen + a wide high-resolution crop around your cursor (`Ctrl + Alt + V` to quit).

## Setup (Windows)
1. `python -m venv .venv`
2. `.\.venv\Scripts\Activate.ps1`
3. `pip install -r requirements.txt`
4. Create a `.env` file with:
   ```env
   GEMINI_API_KEY=your_key_here
   GEMINI_MODEL=gemini-helium