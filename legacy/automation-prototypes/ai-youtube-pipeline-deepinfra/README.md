# AI Faceless YouTube Pipeline - Multi-Channel Edition

A fully automated multi-channel YouTube video generation system powered by DeepInfra's AI models.

## Features

- **Multi-Channel Support**: Run multiple independent YouTube channels with unique themes, tones, and visual styles
- **AI-Powered Content**: Generate topics, scripts, voiceovers, and visuals using DeepInfra's models
- **Automated Pipeline**: From idea to upload, fully automated video creation
- **Web Dashboard**: FastAPI-based dashboard for monitoring and manual triggers
- **Scheduled Automation**: APScheduler for concurrent multi-channel runs

## Architecture

### Modules

1. **Topic Generator**: Generate viral video ideas using DeepSeek-V3.1
2. **Script Writer**: Create cinematic narration scripts
3. **TTS Generator**: Lifelike voiceovers using Kokoro-82M
4. **Visual Generator**: Cinematic images (FLUX-1-dev) and motion clips (SeeDance-I2V)
5. **Video Editor**: Compose final videos with MoviePy
6. **Metadata Generator**: SEO-optimized titles, descriptions, and tags
7. **Upload Logger**: SQLite database for tracking uploads
8. **Dashboard & Scheduler**: Web interface and automated scheduling

## Setup

1. Install dependencies:
\`\`\`bash
pip install -r requirements.txt
\`\`\`

2. Configure your API key in `config.yaml`:
\`\`\`yaml
deepinfra_api_key: "YOUR_DEEPINFRA_API_KEY"
\`\`\`

3. Customize channels in `config.yaml` with your desired themes, tones, and visual styles

4. Run the dashboard:
\`\`\`bash
python main.py
\`\`\`

5. Access the dashboard at `http://localhost:8000`

## Configuration

Each channel can be configured with:
- **Theme**: Content focus (e.g., "spiritual awakening", "stoicism")
- **Tone**: Narrative style (e.g., "cinematic and meditative")
- **TTS Voice**: Kokoro voice ID (e.g., "af_bella", "am_michael")
- **Visual Mode**: "image" or "motion" for static or animated visuals
- **Asset Folders**: Custom music, overlays, and LUTs per channel

## Usage

### Manual Trigger
- Select a channel from the dashboard dropdown
- Click "Generate + Upload Video" to run the pipeline

### Automated Scheduling
- Channels run automatically based on `schedule_interval_minutes` in config
- Each channel operates independently on its own schedule

## Output Structure

\`\`\`
output/
├── audio/          # Generated voiceovers
├── visuals/        # Generated images and motion clips
├── videos/         # Final rendered videos
└── metadata/       # SEO metadata JSON files
\`\`\`

## Models Used

- **Text Generation**: DeepSeek-V3.1
- **Text-to-Speech**: Kokoro-82M
- **Image Generation**: FLUX-1-dev
- **Motion Generation**: SeeDance-I2V

## Future Enhancements

- Sentiment-driven LUT and music selection
- Emotion-based multi-voice blending
- AI thumbnail generation
- YouTube Data API v3 integration
- Cloud-based distributed scheduler
