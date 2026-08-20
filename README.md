# clip-machine

Turn a YouTube interview clip into a vertical (1080x1920) quote-post video:
hashtag bar + quote box with one highlighted keyword, burned onto a cropped
clip. Built for the "faceless clip page" content format (find footage,
re-cut, add a hook + hashtags, post).

## Usage

```
python3 clipmaker.py \
  --url "https://youtu.be/VIDEO_ID" \
  --start 0:12 --end 0:33 \
  --hashtags "#Entrepreneurship #Leadership #StartupLife" \
  --quote "Anyone who wants to make more than they take, has my respect" \
  --highlight respect \
  --output out.mp4
```

Requires `yt-dlp`, `ffmpeg`, and Pillow (`pip install pillow`).

## Legal note

Fair use for redistributing whole interview segments is a case-by-case
defense, not a guarantee — platforms can still strike/claim even when the
legal argument is reasonable. Use at your own risk.
