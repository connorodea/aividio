#!/usr/bin/env python3
"""Fetch YouTube transcript and output as JSON."""
import json
import sys

from youtube_transcript_api import YouTubeTranscriptApi

def main():
    if len(sys.argv) < 2:
        print(json.dumps({"error": "No video ID provided"}), file=sys.stderr)
        sys.exit(1)

    video_id = sys.argv[1]
    try:
        ytt_api = YouTubeTranscriptApi()
        transcript = ytt_api.fetch(video_id)
        entries = [
            {"text": e.text, "start": e.start, "duration": e.duration}
            for e in transcript
        ]
        print(json.dumps(entries))
    except Exception as e:
        print(json.dumps({"error": str(e)}), file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()
