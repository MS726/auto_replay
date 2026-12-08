PROGRESS_ARGUMENTS = ("-progress", "pipe:1", "-stats_period", "0.5")


async def read_media_progress(reader, on_media_time):
    async for line in reader:
        field, _, value = line.strip().partition(b"=")
        if field == b"out_time_us" and value.isdigit():
            on_media_time(int(value) / 1_000_000)
