"""Desktop-only KIE tariffs. Quotes bound holds, never determine actual charges."""
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class KieChat:
    name: str
    context: int
    output: int
    input_rate: int
    output_rate: int
    tools: bool = True
    thinking: bool = False
    full_output_hold: bool = False
    write_rate: int = 0

    explicit_write_rate: int = 0
    explicit_read_rate: int = 0
    estimated_write_buffer: int = 0

    def hold(self, output_limit: int, *, explicit: bool = False) -> int:
        # Codex can bill a cache write at 75/M. The OpenAI and Codex routes
        # don't document a hard caller output cap, so reserve their full limit.
        output = self.output if self.full_output_hold else output_limit
        # Claude is only quoted for 5-minute ephemeral writes when eligible.
        rate = max(self.write_rate, self.input_rate, (self.explicit_write_rate + self.estimated_write_buffer) if explicit else 0)
        micros = self.context * rate + output * self.output_rate
        return (micros + 999_999) // 1_000_000


KIE_CHATS = {
    # Haiku cache estimates from rounded receipts, never settlement rates.
    # Add a 20% reserve margin to the estimated 5-minute write.
    'claude-haiku-5-5': KieChat('Claude Haiku 5.5', 1_000_000, 128_000, 12, 60,
                                explicit_write_rate=15, explicit_read_rate=1, estimated_write_buffer=3),
    'gpt-6-1-terra': KieChat('GPT-6.1 Terra', 1_050_000, 128_000, 60, 300, full_output_hold=True, write_rate=75),
    'gemini-4-hydrogen': KieChat('Gemini 4 Hydrogen', 1_000_000, 64_000, 120, 600, tools=False, full_output_hold=True),
    'claude-sonnet-5-6': KieChat('Claude Sonnet 5.6', 1_000_000, 128_000, 160, 800, thinking=True,
                                  explicit_write_rate=200, explicit_read_rate=8),
}


def valid_cost(value, maximum):
    return (isinstance(value, Decimal) and value.is_finite() and 0 <= value <= maximum
            and value == value.quantize(Decimal('0.000001')))
