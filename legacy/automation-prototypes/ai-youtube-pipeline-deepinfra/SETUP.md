# Setup Guide

## Prerequisites

- Python 3.8 or higher
- FFmpeg installed on your system
- DeepInfra API key

## Installation

1. Clone or download this repository

2. Install Python dependencies:
\`\`\`bash
pip install -r requirements.txt
\`\`\`

3. Install FFmpeg:
   - **macOS**: `brew install ffmpeg`
   - **Ubuntu/Debian**: `sudo apt-get install ffmpeg`
   - **Windows**: Download from https://ffmpeg.org/download.html

4. Copy `config.yaml` and add your DeepInfra API key:
\`\`\`yaml
deepinfra_api_key: "YOUR_DEEPINFRA_API_KEY"
\`\`\`

## Configuration

### Get DeepInfra API Key

1. Sign up at https://deepinfra.com
2. Navigate to API Keys section
3. Create a new API key
4. Copy the key to `config.yaml`

### Configure Channels

Edit `config.yaml` to customize your channels:

\`\`\`yaml
channels:
  - name: "YourChannelName"
    theme: "your content theme"
    tone: "your desired tone"
    tts_voice: "af_bella"  # or am_michael, bf_emma
    visual_mode: "motion"  # or "image"
    music_folder: "assets/music/your_folder/"
    overlay_folder: "assets/overlays/your_folder/"
    lut_folder: "assets/luts/your_folder/"
\`\`\`

### Available TTS Voices

- `af_bella` - Female, warm and engaging
- `am_michael` - Male, calm and authoritative
- `bf_emma` - Female, energetic and modern

### Asset Folders (Optional)

Create these folders and add your custom assets:

- `assets/music/` - Background music files (.mp3, .wav)
- `assets/overlays/` - Overlay images (.png with transparency)
- `assets/luts/` - Color grading LUT files

If folders don't exist, the system will work without them.

## Running the Application

### Start the Dashboard

\`\`\`bash
python main.py
\`\`\`

Then open http://localhost:8000 in your browser.

### Manual Pipeline Run

\`\`\`python
from pipeline import VideoPipeline

pipeline = VideoPipeline()
result = pipeline.run_for_channel("SpiritualMind")
\`\`\`

## Automated Scheduling

The scheduler automatically runs when you start the dashboard. Each channel generates videos based on the `schedule_interval_minutes` setting in `config.yaml`.

Default: 720 minutes (12 hours)

## Troubleshooting

### FFmpeg not found
- Ensure FFmpeg is installed and in your system PATH
- Test with: `ffmpeg -version`

### API Key errors
- Verify your DeepInfra API key is correct
- Check your API quota at https://deepinfra.com

### Memory issues
- Reduce the number of visuals generated (edit `visual_generator.py`)
- Use "image" mode instead of "motion" for lower memory usage

### Video rendering slow
- This is normal for high-quality videos
- Consider using a faster preset in `video_editor.py`

## Next Steps

1. Generate your first video using the dashboard
2. Customize channel themes and tones
3. Add custom music and overlays
4. Set up automated scheduling
5. (Future) Integrate with YouTube Data API for real uploads
