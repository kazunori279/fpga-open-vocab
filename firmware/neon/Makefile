# Host verification suite for firmware/neon/*.c against both SigLIP and Gemma exports.

CC      ?= cc
CFLAGS  := -O2 -Wall -Wextra -I..
NEON_CF := $(CFLAGS) -Werror
BUILD   := build
SIGLIP  := ../../model/runs/so400m-full-a05/export
GEMMA   := ../../model/runs/compare43-gemma-s30k-seed0/export

.PHONY: all test test-siglip test-gemma clean

all: test

$(BUILD):
	mkdir -p $(BUILD)

$(BUILD)/encoder.o: encoder.c ../encoder.h | $(BUILD)
	$(CC) $(NEON_CF) -c -o $@ $<

$(BUILD)/encoder_fast.o: encoder_fast.c ../encoder_fast.h ../encoder.h | $(BUILD)
	$(CC) $(NEON_CF) -c -o $@ $<

$(BUILD)/encoder_fast_dsp.o: encoder_fast.c ../encoder_fast.h ../encoder.h ../dsp_shim.h | $(BUILD)
	$(CC) $(NEON_CF) -DFGX_DSP_SHIM -c -o $@ $<

$(BUILD)/gemm_wire.o: gemm_wire.c ../gemm_wire.h ../gemm_host.h | $(BUILD)
	$(CC) $(NEON_CF) -c -o $@ $<

$(BUILD)/gemm_block.o: gemm_block.c ../gemm_block.h ../gemm_wire.h ../encoder.h | $(BUILD)
	$(CC) $(NEON_CF) -c -o $@ $<

$(BUILD)/gemm_plan.o: gemm_plan.c ../gemm_plan.h ../gemm_block.h ../gemm_wire.h ../encoder.h | $(BUILD)
	$(CC) $(NEON_CF) -c -o $@ $<

$(BUILD)/test_encoder: ../test_encoder.c $(BUILD)/encoder.o | $(BUILD)
	$(CC) $(CFLAGS) -o $@ ../test_encoder.c $(BUILD)/encoder.o -lm

$(BUILD)/test_encoder_fast: ../test_encoder_fast.c $(BUILD)/encoder.o $(BUILD)/encoder_fast.o | $(BUILD)
	$(CC) $(CFLAGS) -o $@ ../test_encoder_fast.c $(BUILD)/encoder.o $(BUILD)/encoder_fast.o -lm

$(BUILD)/test_encoder_fast_dsp: ../test_encoder_fast.c $(BUILD)/encoder.o $(BUILD)/encoder_fast_dsp.o | $(BUILD)
	$(CC) $(CFLAGS) -DFGX_DSP_SHIM -o $@ ../test_encoder_fast.c $(BUILD)/encoder.o $(BUILD)/encoder_fast_dsp.o -lm

$(BUILD)/test_gemm_wire: ../test_gemm_wire.c $(BUILD)/gemm_wire.o | $(BUILD)
	$(CC) $(CFLAGS) -o $@ ../test_gemm_wire.c $(BUILD)/gemm_wire.o

$(BUILD)/test_gemm_plan: ../test_gemm_plan.c $(BUILD)/gemm_plan.o $(BUILD)/gemm_block.o $(BUILD)/gemm_wire.o $(BUILD)/encoder.o | $(BUILD)
	$(CC) $(CFLAGS) -o $@ ../test_gemm_plan.c $(BUILD)/gemm_plan.o $(BUILD)/gemm_block.o $(BUILD)/gemm_wire.o $(BUILD)/encoder.o -lm

BINS := $(BUILD)/test_encoder $(BUILD)/test_encoder_fast $(BUILD)/test_encoder_fast_dsp \
        $(BUILD)/test_gemm_wire $(BUILD)/test_gemm_plan

test: $(BINS)
	@echo "=== test_gemm_wire ==="
	$(BUILD)/test_gemm_wire
	@$(MAKE) test-siglip
	@$(MAKE) test-gemma

test-siglip: $(BINS)
	@echo "=== SigLIP export ($(SIGLIP)) ==="
	$(BUILD)/test_encoder $(SIGLIP)
	$(BUILD)/test_encoder_fast $(SIGLIP)
	$(BUILD)/test_encoder_fast_dsp $(SIGLIP)
	$(BUILD)/test_gemm_plan $(SIGLIP)

test-gemma: $(BINS)
	@echo "=== Gemma export ($(GEMMA)) ==="
	$(BUILD)/test_encoder $(GEMMA)
	$(BUILD)/test_encoder_fast $(GEMMA)
	$(BUILD)/test_encoder_fast_dsp $(GEMMA)
	$(BUILD)/test_gemm_plan $(GEMMA)

clean:
	rm -rf $(BUILD)
