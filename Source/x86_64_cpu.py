from __future__ import annotations

"""Small, deliberately incomplete x86-64 interpreter for guest-side tests.

Only a documented instruction subset is supported. SYSCALL raises a guest trap;
no host syscall or operating-system API is ever invoked.
"""

from dataclasses import dataclass
from enum import Enum

from guest_memory import GuestAddressSpace, GuestMemoryError

MASK64 = 0xFFFFFFFFFFFFFFFF
FLAG_CF = 1 << 0
FLAG_ZF = 1 << 6
FLAG_SF = 1 << 7
FLAG_OF = 1 << 11
REGISTERS = (
    "rax", "rcx", "rdx", "rbx", "rsp", "rbp", "rsi", "rdi",
    "r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15",
)


class CpuError(RuntimeError):
    pass


class GuestTrap(CpuError):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


class CpuStopReason(str, Enum):
    BUDGET = "instruction-budget"
    HALTED = "halted"
    TRAP = "guest-trap"
    FAULT = "guest-fault"


@dataclass(frozen=True)
class CpuRunResult:
    reason: CpuStopReason
    instructions: int
    rip: int
    message: str = ""


class X86_64Cpu:
    def __init__(self, memory: GuestAddressSpace, *, entry_point: int, stack_pointer: int,
                 return_sentinel: int = 0xFFFFFFFFFFFFFFF0):
        self.memory = memory
        self.registers = {name: 0 for name in REGISTERS}
        self.rip = entry_point & MASK64
        self.rflags = 0x2
        self.registers["rsp"] = stack_pointer & MASK64
        self.return_sentinel = return_sentinel & MASK64
        self.halted = False
        self.last_trap: str | None = None

    def reg(self, name: str) -> int:
        return self.registers[name.lower()] & MASK64

    def set_reg(self, name: str, value: int) -> None:
        self.registers[name.lower()] = value & MASK64

    def _fetch(self, size: int) -> bytes:
        data = self.memory.read(self.rip, size, execute=True)
        self.rip = (self.rip + size) & MASK64
        return data

    def _u8(self) -> int:
        return self._fetch(1)[0]

    def _u32(self) -> int:
        return int.from_bytes(self._fetch(4), "little", signed=False)

    def _s8(self) -> int:
        return int.from_bytes(self._fetch(1), "little", signed=True)

    def _s32(self) -> int:
        return int.from_bytes(self._fetch(4), "little", signed=True)

    def _set_zs(self, value: int) -> None:
        value &= MASK64
        self.rflags = (self.rflags & ~(FLAG_ZF | FLAG_SF))
        if value == 0:
            self.rflags |= FLAG_ZF
        if value & (1 << 63):
            self.rflags |= FLAG_SF

    def _decode_modrm_registers(self, rex: int) -> tuple[int, int]:
        modrm = self._u8()
        mod = modrm >> 6
        reg = ((modrm >> 3) & 7) | (((rex >> 2) & 1) << 3)
        rm = (modrm & 7) | ((rex & 1) << 3)
        if mod != 3:
            raise CpuError("This early interpreter currently supports register-direct ModRM only.")
        return reg, rm

    def step(self) -> None:
        if self.halted:
            return
        rex = 0
        opcode = self._u8()
        if 0x40 <= opcode <= 0x4F:
            rex = opcode
            opcode = self._u8()
        rex_w = bool(rex & 0x8)

        if opcode == 0x90:  # NOP
            return
        if opcode == 0xF4:  # HLT
            self.halted = True
            return
        if opcode == 0xCC:
            raise GuestTrap("INT3", "Гостевая программа выполнила INT3.")
        if opcode == 0x0F:
            second = self._u8()
            if second == 0x05:
                raise GuestTrap("SYSCALL", "Гостевая программа запросила системный вызов; хост не вызывается.")
            if second in (0x84, 0x85):
                delta = self._s32()
                zero = bool(self.rflags & FLAG_ZF)
                if (second == 0x84 and zero) or (second == 0x85 and not zero):
                    self.rip = (self.rip + delta) & MASK64
                return
            raise CpuError(f"Unsupported two-byte opcode 0F {second:02X}.")
        if 0xB8 <= opcode <= 0xBF:
            reg = (opcode - 0xB8) | ((rex & 1) << 3)
            if rex_w:
                value = int.from_bytes(self._fetch(8), "little")
            else:
                value = self._u32()
            self.set_reg(REGISTERS[reg], value)
            return
        if 0x50 <= opcode <= 0x57:  # PUSH r64
            reg = (opcode - 0x50) | ((rex & 1) << 3)
            rsp = (self.reg("rsp") - 8) & MASK64
            self.memory.write_u64(rsp, self.reg(REGISTERS[reg]))
            self.set_reg("rsp", rsp)
            return
        if 0x58 <= opcode <= 0x5F:  # POP r64
            reg = (opcode - 0x58) | ((rex & 1) << 3)
            rsp = self.reg("rsp")
            value = self.memory.read_u64(rsp)
            self.set_reg("rsp", (rsp + 8) & MASK64)
            self.set_reg(REGISTERS[reg], value)
            return
        if opcode in (0xE9, 0xEB):  # JMP rel32/rel8
            delta = self._s32() if opcode == 0xE9 else self._s8()
            self.rip = (self.rip + delta) & MASK64
            return
        if opcode in (0x74, 0x75):  # JZ/JNZ rel8
            delta = self._s8()
            zero = bool(self.rflags & FLAG_ZF)
            if (opcode == 0x74 and zero) or (opcode == 0x75 and not zero):
                self.rip = (self.rip + delta) & MASK64
            return
        if opcode == 0xE8:  # CALL rel32
            delta = self._s32()
            rsp = (self.reg("rsp") - 8) & MASK64
            self.memory.write_u64(rsp, self.rip)
            self.set_reg("rsp", rsp)
            self.rip = (self.rip + delta) & MASK64
            return
        if opcode == 0xC3:  # RET
            rsp = self.reg("rsp")
            target = self.memory.read_u64(rsp)
            self.set_reg("rsp", (rsp + 8) & MASK64)
            if target == self.return_sentinel:
                self.halted = True
            else:
                self.rip = target
            return
        if opcode in (0x89, 0x8B, 0x31, 0x33, 0x01, 0x03, 0x29, 0x2B, 0x39, 0x3B):
            reg, rm = self._decode_modrm_registers(rex)
            if opcode == 0x89:  # MOV r/m64, r64
                self.set_reg(REGISTERS[rm], self.reg(REGISTERS[reg]))
            elif opcode == 0x8B:  # MOV r64, r/m64
                self.set_reg(REGISTERS[reg], self.reg(REGISTERS[rm]))
            elif opcode in (0x31, 0x33):  # XOR
                dest, source = (rm, reg) if opcode == 0x31 else (reg, rm)
                value = self.reg(REGISTERS[dest]) ^ self.reg(REGISTERS[source])
                self.set_reg(REGISTERS[dest], value)
                self.rflags &= ~(FLAG_CF | FLAG_OF)
                self._set_zs(value)
            elif opcode in (0x01, 0x03):  # ADD
                dest, source = (rm, reg) if opcode == 0x01 else (reg, rm)
                left, right = self.reg(REGISTERS[dest]), self.reg(REGISTERS[source])
                value = (left + right) & MASK64
                self.set_reg(REGISTERS[dest], value)
                self.rflags &= ~(FLAG_CF | FLAG_OF)
                if left + right > MASK64:
                    self.rflags |= FLAG_CF
                if (~(left ^ right) & (left ^ value) & (1 << 63)):
                    self.rflags |= FLAG_OF
                self._set_zs(value)
            elif opcode in (0x29, 0x2B, 0x39, 0x3B):  # SUB/CMP
                dest, source = (rm, reg) if opcode in (0x29, 0x39) else (reg, rm)
                left, right = self.reg(REGISTERS[dest]), self.reg(REGISTERS[source])
                value = (left - right) & MASK64
                self.rflags &= ~(FLAG_CF | FLAG_OF)
                if left < right:
                    self.rflags |= FLAG_CF
                if ((left ^ right) & (left ^ value) & (1 << 63)):
                    self.rflags |= FLAG_OF
                self._set_zs(value)
                if opcode in (0x29, 0x2B):
                    self.set_reg(REGISTERS[dest], value)
            return
        raise CpuError(f"Unsupported x86-64 opcode 0x{opcode:02X} at 0x{(self.rip - 1) & MASK64:X}.")

    def run(self, *, max_instructions: int = 100_000) -> CpuRunResult:
        if max_instructions <= 0:
            raise ValueError("Instruction budget must be positive.")
        executed = 0
        while executed < max_instructions and not self.halted:
            try:
                self.step()
                executed += 1
            except GuestTrap as exc:
                self.last_trap = exc.kind
                return CpuRunResult(CpuStopReason.TRAP, executed, self.rip, str(exc))
            except (CpuError, GuestMemoryError, ValueError) as exc:
                return CpuRunResult(CpuStopReason.FAULT, executed, self.rip, str(exc))
        if self.halted:
            return CpuRunResult(CpuStopReason.HALTED, executed, self.rip)
        return CpuRunResult(CpuStopReason.BUDGET, executed, self.rip, "Инструкция остановлена по лимиту шага.")
