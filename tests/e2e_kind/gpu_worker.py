"""Worker of test_real_vast_flow.py; runs inside the rental with only python3.

GET /healthz            200
GET /job?seed=1&rounds=1000000
    Every one of THREADS GPU threads applies x = x * A + C (mod 2^32) ``rounds``
    times to seed + its number. Answers the first results and the time. The test
    computes the same values itself, so the answer proves that the GPU worked.
"""

import ctypes
import http.server
import json
import os
import time
from urllib.parse import parse_qs, urlsplit

THREADS, BLOCK = 1 << 20, 256
PTX = b"""
.version 6.0
.target sm_50
.address_size 64
.visible .entry work(.param .u64 out, .param .u32 seed, .param .u32 rounds) {
  .reg .u32 %x, %n, %t, %b, %w;
  .reg .u64 %o, %i;
  .reg .pred %p;
  ld.param.u64 %o, [out];
  cvta.to.global.u64 %o, %o;
  ld.param.u32 %x, [seed];
  ld.param.u32 %n, [rounds];
  mov.u32 %b, %ctaid.x;
  mov.u32 %w, %ntid.x;
  mov.u32 %t, %tid.x;
  mad.lo.u32 %t, %b, %w, %t;
  add.u32 %x, %x, %t;
again:
  mad.lo.u32 %x, %x, 1664525, 1013904223;
  sub.u32 %n, %n, 1;
  setp.ne.u32 %p, %n, 0;
  @%p bra again;
  mul.wide.u32 %i, %t, 4;
  add.u64 %o, %o, %i;
  st.global.u32 [%o], %x;
  ret;
}
"""


def run(seed, rounds):
    cuda = ctypes.CDLL("libcuda.so.1")

    def call(name, *args):
        code = getattr(cuda, name)(*args)
        if code:
            raise RuntimeError(f"{name}: error {code}")

    device, context = ctypes.c_int(), ctypes.c_void_p()
    module, function = ctypes.c_void_p(), ctypes.c_void_p()
    memory = ctypes.c_uint64()
    call("cuInit", 0)
    call("cuDeviceGet", ctypes.byref(device), 0)
    name = ctypes.create_string_buffer(100)
    call("cuDeviceGetName", name, 100, device)
    call("cuDevicePrimaryCtxRetain", ctypes.byref(context), device)
    call("cuCtxSetCurrent", context)
    call("cuModuleLoadData", ctypes.byref(module), PTX)
    call("cuModuleGetFunction", ctypes.byref(function), module, b"work")
    call("cuMemAlloc_v2", ctypes.byref(memory), ctypes.c_size_t(THREADS * 4))
    values = (memory, ctypes.c_uint32(seed), ctypes.c_uint32(rounds))
    pointers = (ctypes.c_void_p * 3)(*(ctypes.addressof(value) for value in values))
    start = time.time()
    call("cuLaunchKernel", function, THREADS // BLOCK, 1, 1, BLOCK, 1, 1, 0, None, pointers, None)
    call("cuCtxSynchronize")
    seconds = time.time() - start
    out = (ctypes.c_uint32 * 8)()
    call("cuMemcpyDtoH_v2", out, memory, ctypes.c_size_t(ctypes.sizeof(out)))
    call("cuMemFree_v2", memory)
    call("cuModuleUnload", module)
    return {"gpu": name.value.decode(), "seconds": round(seconds, 2), "results": list(out)}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        code, answer = 404, {}
        if url.path == "/healthz":
            code, answer = 200, {"release": os.environ.get("RELEASE")}
        elif url.path == "/job":
            query = parse_qs(url.query)
            try:
                code, answer = 200, run(int(query["seed"][0]), int(query["rounds"][0]))
            except Exception as exc:
                code, answer = 500, {"error": str(exc)}
        body = json.dumps(answer).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        return


if __name__ == "__main__":
    http.server.ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
