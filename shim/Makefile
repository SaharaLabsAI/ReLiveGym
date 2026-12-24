# libvtime. `make -C shim` -> shim/build/libvtime.so for the
# architecture of the compiler (aarch64 or x86_64).
#
# Every src/*.c is compiled and linked: an extension group adds its source
# file and nothing here changes.
#
#   make VT_P2B=0     leave explicit file times (the utime family, src/files.c) uninterposed;
#                     the default is 1, reported as vtime_stats()->p2b
#   make VT_PROCFS=0  leave the /proc time rewriting (src/procfs.c) out;
#                     the default is 1
#   make clean

CC      ?= gcc
VT_P2B  ?= 1
VT_PROCFS ?= 1
BUILD   ?= build

SRCS := $(sort $(wildcard src/*.c))
HDRS := $(wildcard src/*.h)
OBJS := $(patsubst src/%.c,$(BUILD)/%.o,$(SRCS))

# The library's flags. _FORTIFY_SOURCE is turned off for the library itself
# (some toolchains default it on, and the fortified inline definitions of
# poll() etc. would collide with ours); null-pointer checks on parameters
# libc declares nonnull must survive. Unwind tables are asked for by name
# (they are the compiler's default on both architectures): thread
# cancellation and pthread_exit unwind through the wrappers' frames (the
# blocking call of a wait, the pthread_exit wrapper), and the cleanup
# handlers and destructors of the frames above them must still run.
CFLAGS_VT := -std=gnu11 -fPIC -O2 -fvisibility=hidden -ftls-model=initial-exec \
             -fno-delete-null-pointer-checks -fasynchronous-unwind-tables \
             -U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=0 \
             -DVT_P2B=$(VT_P2B) -DVT_PROCFS=$(VT_PROCFS) -Wall -Wextra -Wno-nonnull-compare $(CFLAGS)
LDFLAGS_VT := -shared -Wl,-Bsymbolic-functions -Wl,-z,nodelete -Wl,-soname,libvtime.so $(LDFLAGS)

all: $(BUILD)/libvtime.so

$(BUILD)/libvtime.so: $(OBJS)
	$(CC) $(LDFLAGS_VT) -o $@ $(OBJS)

$(BUILD)/%.o: src/%.c $(HDRS) Makefile | $(BUILD)
	$(CC) $(CFLAGS_VT) -c -o $@ $<

$(BUILD):
	mkdir -p $(BUILD)

clean:
	rm -rf $(BUILD)

.PHONY: all clean
