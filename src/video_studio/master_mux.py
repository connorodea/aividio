"""Copy a native picture and approved sound and text with bounded, sequential disk reads."""

from __future__ import annotations

import heapq
import sys
from pathlib import Path


def copy_tracks(native: Path, approved: Path, target: Path) -> None:
    # Available with Studio's local alignment extra. The caller uses FFmpeg for other installations.
    import av

    def packets(container, streams, output):
        for packet in container.demux(*streams):
            if packet.dts is None:
                continue
            time = packet.dts * packet.time_base
            packet.stream = output[packet.stream.index]
            yield time, packet

    # Packet-sized reads and writes are expensive on a shared spinning media disk.
    chunk = 8 * 1024 * 1024
    with (
        native.open("rb", buffering=chunk) as picture_file,
        approved.open("rb", buffering=chunk) as source_file,
        av.open(picture_file, buffer_size=chunk) as picture,
        av.open(source_file, buffer_size=chunk) as source,
    ):
        video = picture.streams.video[0]
        tracks = [*source.streams.audio, *source.streams.subtitles]
        if source.chapters() or any(track.codec_context.name not in {"aac", "mov_text"} for track in tracks):
            raise ValueError("Use the general FFmpeg remuxer for this track layout")
        count = video.frames + sum(track.frames for track in tracks)
        # Reserving the sample tables keeps the movie header ahead of the media for streaming.
        options = {"moov_size": str(min(32 << 20, 65536 + 48 * count)), "write_tmcd": "0"}
        with (
            target.open("w+b", buffering=chunk) as dest,
            av.open(dest, "w", format="mp4", options=options, buffer_size=chunk) as movie,
        ):

            def copy_stream(stream):
                new = movie.add_stream_from_template(stream)
                new.time_base = stream.time_base
                new.metadata.update(stream.metadata)
                new.disposition = stream.disposition
                return new

            output_video = {video.index: copy_stream(video)}
            outputs = {track.index: copy_stream(track) for track in tracks}
            movie.metadata.update(source.metadata)
            movie.start_encoding()
            sources = [packets(picture, [video], output_video)]
            if tracks:
                sources.append(packets(source, tracks, outputs))
            for _, packet in heapq.merge(*sources, key=lambda row: row[0]):
                movie.mux(packet)


if __name__ == "__main__":
    copy_tracks(*(Path(arg) for arg in sys.argv[1:]))
