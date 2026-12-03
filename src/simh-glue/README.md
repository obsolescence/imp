# simh-glue — the three files this project changes inside SIMH

The panel is a front panel for H316, so the glue has to live in the simulator. It is
the only part of this repository that is not standalone: everything else builds
against it.

`h316-panel.patch` touches exactly three files in a SIMH 4.x zoo checkout:

    H316/h316_panel.c   new. The whole panel glue: switch scanning in the mux thread
                        through the panel layer, compose, key-in, MA transfers, the
                        halt wait, SI stepping and the POWER kill switch.
    H316/h316_cpu.c     modified. Y and M promoted to CPU state, the register sample,
                        the run/stop loop around the instruction loop, the per
                        instruction step check, and the HALT wait hook.
    makefile            modified. The PANEL=1 build block that links the panel layer
                        and the pinctrl library into BIN/h316.

Apply it to a checkout kept at `src/open-simh`:

    cd src/open-simh
    patch -p1 < ../simh-glue/h316-panel.patch
    make PANEL=1 h316
    cd /opt/imp && make privileges          # the linker drops the capabilities

The patch applies cleanly to the zoo version this project was built against and
reproduces the working tree byte for byte. Nothing else in SIMH is modified: the
stock `make h316` build is untouched and `IMP_PANEL=0` on the panel build behaves
exactly like it.
