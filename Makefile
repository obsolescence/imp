# IMP front panel — build
#
# Plain make, no autotools: the same kind of build the SIMH simulator uses.
#
#   make              build build/imp-panel-test and build/imp-panel-test2
#   make links        put the symlinks in bin/ (the PiDP-10/11 tradition: bin/
#                     holds links, the binaries stay where they build)
#   make privileges   give the testers setuid and cap_sys_nice, the simulator
#                     cap_sys_nice only — needs sudo, run after every build
#   make clean
#
# The test program needs no root when the user is in group 'gpio': the pinctrl
# library opens /dev/gpiomem, which is root:gpio 0660. The installer sets that
# group up. cap_sys_nice is a separate thing — it is what allows the multiplexing
# thread to take SCHED_FIFO.

CC      ?= cc
CFLAGS  ?= -O2 -Wall -Wextra -std=gnu11
CFLAGS  += -Isrc/pinctrl -Isrc/panel
LDLIBS  += -lpthread

BIN   = build/imp-panel-test
BIN2  = build/imp-panel-test2

# Vendored pinctrl library (see src/pinctrl/README.md). The per-SoC backends are
# all compiled in; gpiolib picks one at runtime from the device tree.
PINCTRL_SRC = src/pinctrl/gpiolib.c \
              src/pinctrl/gpiochip_bcm2835.c \
              src/pinctrl/gpiochip_bcm2712.c \
              src/pinctrl/gpiochip_rp1.c \
              src/pinctrl/util.c

# The engine and the board map are separate files: panel.c knows how to scan a
# matrix, board_imp.c knows this matrix's pins.
PANEL_SRC = src/panel/panel.c src/panel/board_imp.c

# The simulator is built by its own makefile (make PANEL=1 h316 in src/open-simh),
# but its privileges are handled here so there is one place to remember.
SIMH_BIN = src/open-simh/BIN/h316

SRC   = $(PINCTRL_SRC) $(PANEL_SRC) src/tester/panel-test.c
SRC2  = $(PINCTRL_SRC) $(PANEL_SRC) src/tester/panel-test2.c
HDR   = src/panel/panel.h src/panel/board_imp.h src/pinctrl/gpiolib.h \
        src/pinctrl/gpiochip.h src/pinctrl/util.h

all: $(BIN) $(BIN2)

$(BIN): $(SRC) $(HDR)
	@mkdir -p build
	$(CC) $(CFLAGS) -o $@ $(SRC) $(LDLIBS)

$(BIN2): $(SRC2) $(HDR)
	@mkdir -p build
	$(CC) $(CFLAGS) -o $@ $(SRC2) $(LDLIBS)

# bin/ is links only: one place to look, one place to put in PATH, no stale
# copies of binaries left behind by a rebuild.
links:
	@mkdir -p bin
	@for pair in \
	    "imp-panel-test:build/imp-panel-test" \
	    "imp-panel-test2:build/imp-panel-test2" \
	    "imp:src/open-simh/BIN/h316"; do \
		name=$${pair%%:*}; target=$${pair#*:}; \
		[ -e "$$target" ] || continue; \
		rm -f bin/$$name; ln -s "../$$target" bin/$$name; \
		printf '  bin/%s -> ../%s\n' "$$name" "$$target"; \
	done

# --- privileges ------------------------------------------------------------
#
# Why this is a target of its own and not part of 'all':
#   * both settings live in file metadata — the setuid bit in the inode mode and
#     cap_sys_nice in a file extended attribute — and the linker REPLACES the
#     file on every relink, so they are silently lost at each build. That is
#     exactly why it has to be re-applied after every rebuild;
#   * they need root, so wiring this into 'all' would make every 'make' demand a
#     password, which breaks building in a script or a CI job.
#
#   make && make privileges          (or: sudo make privileges)
#
# The work lives in scripts/imp-privileges, installed as root and argument-free,
# so that this target needs no password: the sudoers rule names that one path
# and nothing else. If the helper is not installed, the install lines are
# printed and nothing is changed.
PRIV_HELPER = /usr/local/sbin/imp-privileges

privileges: $(BIN) $(BIN2)
	@if [ -x $(PRIV_HELPER) ] && sudo -n $(PRIV_HELPER); then \
		getcap $(BIN) $(BIN2) $(SIMH_BIN) 2>/dev/null || true; \
	elif [ "$$(id -u)" = 0 ]; then \
		sh scripts/imp-privileges; \
	else \
		echo "privileges NOT applied. Install the helper once, as root:"; \
		echo "  install -o root -g root -m 755 scripts/imp-privileges $(PRIV_HELPER)"; \
		echo "  printf '%s\\n' 'pi ALL=(root) NOPASSWD: $(PRIV_HELPER)' > /etc/sudoers.d/imp-privileges"; \
		echo "  chmod 440 /etc/sudoers.d/imp-privileges"; \
	fi

clean:
	rm -f $(BIN) $(BIN2)
	rmdir build 2>/dev/null || true

.PHONY: all clean privileges links
