"""Whisper transcription in a child process (512MB Render tier).

Running faster-whisper here means the model + ctranslate2 memory is
returned to the OS when this process exits, before OpenCV/ffmpeg run
in the parent. Prints one JSON line: {engine, language, segments}.
"""
import json
import os
import sys


def main():
    audio = sys.argv[1]
    from faster_whisper import WhisperModel

    model = WhisperModel(
        os.getenv("WHISPER_MODEL", "tiny"),
        device="cpu",
        compute_type="int8",
        cpu_threads=1,
        num_workers=1,
    )
    segments, info = model.transcribe(
        audio,
        beam_size=1,
        best_of=1,
        temperature=0.0,
        vad_filter=True,
        condition_on_previous_text=False,
        word_timestamps=False,
    )
    out = {
        "engine": "faster-whisper",
        "language": info.language,
        "segments": [
            {"start": round(s.start, 2), "end": round(s.end, 2),
             "text": s.text.strip()[:200]}
            for s in segments
        ],
    }
    print(json.dumps(out))


if __name__ == "__main__":
    main()
