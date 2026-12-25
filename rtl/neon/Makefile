# Simulation Makefile for clean-room rtl/neon/ GEMM accelerator & link stack.
# Runs the untouched ../tb_gemm.v and ../tb_gemm_link.v testbenches against
# rtl/neon/*.v and golden vectors generated from firmware/encoder.c.

IVFLAGS := -g2005 -Wall
GEMM    := gemm_tile.v im2col_feed.v
TOPS    := gemm_top.v gemm_link.v $(GEMM)
WTOPS   := gemm_top_wide.v gemm_link.v $(GEMM)
BUILD   := build
VEC     := $(BUILD)/vec
FW      := ../../firmware

# Accept both ../../model/... (relative to rtl/neon) and ../model/... (relative
# to rtl/, matching rtl/Makefile's convention).
MODEL     ?= ../../model/runs/so400m-full-a05/export
MODEL_DIR := $(if $(wildcard $(MODEL)/weights.bin),$(MODEL),../$(MODEL))
KPACK     ?= 0

.PHONY: tb_gemm tb_gemm_link tb_gemm_link_wide vec clean

tb_gemm: $(BUILD)/tb_gemm_k$(KPACK)
	@$(BUILD)/tb_gemm_k$(KPACK)

$(BUILD)/tb_gemm_k$(KPACK): ../tb_gemm.v $(GEMM) $(VEC)/cases.hex
	@mkdir -p $(BUILD)
	iverilog $(IVFLAGS) -DVECDIR=\"$(VEC)\" -I$(VEC) -Ptb.KPACK=$(KPACK) \
	   -o $@ ../tb_gemm.v $(GEMM)

tb_gemm_link: $(BUILD)/tb_gemm_link_k$(KPACK)
	@$(BUILD)/tb_gemm_link_k$(KPACK)

$(BUILD)/tb_gemm_link_k$(KPACK): ../tb_gemm_link.v $(TOPS) $(VEC)/cases.hex
	@mkdir -p $(BUILD)
	iverilog $(IVFLAGS) -DVECDIR=\"$(VEC)\" -I$(VEC) -Ptb.KPACK=$(KPACK) \
	   -o $@ ../tb_gemm_link.v $(TOPS)

tb_gemm_link_wide: $(BUILD)/tb_gemm_link_wide_k$(KPACK)
	@$(BUILD)/tb_gemm_link_wide_k$(KPACK)

$(BUILD)/tb_gemm_link_wide_k$(KPACK): ../tb_gemm_link.v $(WTOPS) $(VEC)/cases.hex
	@mkdir -p $(BUILD)
	iverilog $(IVFLAGS) -DLINK_WIDE -DVECDIR=\"$(VEC)\" -I$(VEC) \
	   -Ptb.KPACK=$(KPACK) -o $@ ../tb_gemm_link.v $(WTOPS)

vec:
	@$(MAKE) --no-print-directory $(VEC)/cases.hex FORCE_VEC=1

$(VEC)/cases.hex: $(FW)/gen_gemm_vec.c $(FW)/gemm_block.c \
                  $(FW)/gemm_block.h $(FW)/encoder.c \
                  $(FW)/encoder.h $(FW)/gemm_wire.c \
                  $(FW)/gemm_wire.h $(MODEL_DIR)/weights.bin $(if $(FORCE_VEC),FORCE,)
	@mkdir -p $(VEC)
	cc -O2 -Wall -Wextra -o $(BUILD)/gen_gemm_vec \
	   $(FW)/gen_gemm_vec.c $(FW)/gemm_block.c \
	   $(FW)/gemm_wire.c $(FW)/encoder.c -lm
	@$(BUILD)/gen_gemm_vec $(MODEL_DIR) $(VEC)

.PHONY: FORCE
FORCE:

clean:
	rm -rf $(BUILD)
