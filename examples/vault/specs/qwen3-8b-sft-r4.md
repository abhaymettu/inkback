---
review_status: waiting_for_ink
review_owner: claude-code
review_round: 0
---
# Qwen3-8B SFT + RLVR: Run 04 Spec

## Config
- `lr: 2e-5` cosine, 3% warmup
- `batch: 256`, 2 epochs, seq 8k
- `LoRA r=32` on q/k/v/o
- Data: 60% OpenMath-2, 25% Synthetic-CoT-v1, 15% CodeContests
- Gate: MATH-500 >= 78.0, LiveCodeBench >= 42.0
- Budget: 8xH100, ~6h, ~$190

## Risk
Synthetic-CoT-v1 has not been deduped against MATH-500 test prompts.

## Review status
- [ ] Approve and launch run
