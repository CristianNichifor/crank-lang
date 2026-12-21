"""One Windows completion port for all admitted peers and guest pipes."""
import asyncio
import time


def network_handles(resources):
    """Only the host ends use overlapped I/O. Guest handles remain synchronous."""
    from asyncio.windows_utils import pipe, PipeHandle

    def pair(overlapped):
        a, b = pipe(overlapped=overlapped)
        return resources.enter_context(PipeHandle(a)), resources.enter_context(PipeHandle(b))

    reader, into_guest = pair((False, True))
    from_guest, writer = pair((True, False))
    return reader, into_guest, from_guest, writer


async def relay(port, stream, child, request, timeout, idle, chunk):
    """Keep one outstanding transfer in each direction per guest."""
    stream.setblocking(False)
    start = time.monotonic()
    end = start + timeout
    idle_end = end if idle is None else start + idle

    def remaining(progress=False):
        nonlocal idle_end
        now = time.monotonic()
        if now >= min(end, idle_end):
            raise TimeoutError('idle stream timed out' if idle_end < end else 'stream session timed out')
        if progress and idle is not None:
            idle_end = now + idle
        return min(end, idle_end) - now

    async def receive():
        while True:
            remaining()
            data = await port.recv(stream, chunk)
            if not data:
                child.stdin.close()
                return
            remaining(progress=True)
            pending = memoryview(data)
            while pending:
                remaining()
                try:
                    sent = await port.send(child.stdin, pending)
                except BrokenPipeError:
                    return
                if not sent:
                    raise BrokenPipeError('no progress writing to guest')
                pending = pending[sent:]

    async def send():
        while True:
            remaining()
            try:
                data = await port.recv(child.stdout, request.capacity())
            except BrokenPipeError:
                data = b''
            request.check(data)
            if not data:
                # The guest can close its output before exiting.
                while child.poll() is None:
                    await asyncio.sleep(min(0.01, remaining()))
                return child.returncode
            pending = memoryview(data)
            while pending:
                remaining()
                sent = await port.send(stream, pending)
                if not sent:
                    raise ConnectionError('no progress writing to peer')
                remaining(progress=True)
                request.sent(sent)
                pending = pending[sent:]

    inbound, outbound = asyncio.create_task(receive()), asyncio.create_task(send())
    active = {inbound, outbound}
    try:
        while True:
            # Progress can only extend idle_end. Recheck both clocks even
            # when neither pending operation completes.
            done, active = await asyncio.wait(active, timeout=remaining(), return_when=asyncio.FIRST_COMPLETED)
            remaining()
            if inbound in done:
                inbound.result()
            if outbound in done:
                return outbound.result()
    finally:
        inbound.cancel()
        outbound.cancel()
        await asyncio.gather(inbound, outbound, return_exceptions=True)


def schedule_windows(args, streams, prepared, running_guest, request_body, chunk):
    from asyncio.windows_events import IocpProactor, ProactorEventLoop
    from asyncio.windows_utils import Popen

    port = IocpProactor()

    async def session(stream, job):
        with stream, running_guest(job, popen=Popen) as child:
            status = await relay(port, stream, child, request_body(stream, args.request_bytes),
                                 args.timeout, args.idle_timeout, chunk)
            return status if status >= 0 else 128 - status

    async def batch():
        jobs = [asyncio.create_task(session(stream, job)) for stream, job in zip(streams, prepared, strict=True)]
        try:
            return await asyncio.gather(*jobs)
        finally:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)

    with asyncio.Runner(loop_factory=lambda: ProactorEventLoop(port)) as runner:
        return runner.run(batch())
