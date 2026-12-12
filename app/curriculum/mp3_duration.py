"""Exact MP3 duration from frame headers, without decoding or extra packages.

Playback checks compare the learner's listened ranges with the recording length,
so the length must come from the file actually served, not from a list built on
another machine.
"""

from pathlib import Path

# MPEG version bits -> (bitrate table key, samples per Layer III frame, sample-rate table)
_SAMPLE_RATES = {
    3: (44100, 48000, 32000),  # MPEG-1
    2: (22050, 24000, 16000),  # MPEG-2
    0: (11025, 12000, 8000),   # MPEG-2.5
}
_BITRATES_KBPS = {
    # Layer III only; index 0 (free format) and 15 (bad) are rejected.
    'v1': (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    'v2': (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}


def _id3v2_size(head: bytes) -> int:
    if len(head) < 10 or head[:3] != b'ID3':
        return 0
    size = (head[6] << 21) | (head[7] << 14) | (head[8] << 7) | head[9]
    footer = 10 if head[5] & 0x10 else 0
    return 10 + size + footer


def _frame(data: bytes, pos: int) -> tuple[int, int, int] | None:
    """Return (frame length, samples, sample rate) for a Layer III header at pos."""
    if pos + 4 > len(data) or data[pos] != 0xFF or (data[pos + 1] & 0xE0) != 0xE0:
        return None
    version = (data[pos + 1] >> 3) & 0x03
    layer = (data[pos + 1] >> 1) & 0x03
    bitrate_index = data[pos + 2] >> 4
    rate_index = (data[pos + 2] >> 2) & 0x03
    padding = (data[pos + 2] >> 1) & 0x01
    if version == 1 or layer != 1 or bitrate_index in (0, 15) or rate_index == 3:
        return None
    rate = _SAMPLE_RATES[version][rate_index]
    bitrate = _BITRATES_KBPS['v1' if version == 3 else 'v2'][bitrate_index] * 1000
    samples = 1152 if version == 3 else 576
    length = samples // 8 * bitrate // rate + padding
    return (length, samples, rate) if length > 4 else None


def _is_info_frame(frame: bytes) -> bool:
    # The tag sits after the side information, whose size depends on the
    # version and channel mode; looking in the first 64 bytes covers all cases.
    head = frame[:64]
    return b'Xing' in head or b'Info' in head or frame[36:40] == b'VBRI'


def mp3_duration_ms(path: Path) -> int | None:
    """Sum the frames of a Layer III stream; None when the file is not one."""
    data = path.read_bytes()
    pos = _id3v2_size(data[:10])
    # Tolerate a little junk between the tag and the first frame.
    limit = min(len(data), pos + 4096)
    while pos < limit and _frame(data, pos) is None:
        pos += 1
    total_samples = 0
    rate = 0
    frames = 0
    while pos < len(data):
        frame = _frame(data, pos)
        if frame is None:
            break
        length, samples, rate = frame
        if pos + length > len(data):
            break
        if not frames and _is_info_frame(data[pos:pos + length]):
            # A Xing/Info/VBRI header frame carries encoder metadata, not audio.
            pos += length
            continue
        total_samples += samples
        frames += 1
        pos += length
    if not frames or not rate:
        return None
    return round(total_samples * 1000 / rate)
