import { describe, expect, it } from "vitest";
import {
  commitSettingDraft,
  editSettingDraft,
  numericInputProps,
  revertSettingDraft,
  validateNumericSetting,
} from "./DeclaredSettings";

const DURATION_SCHEMA = { type: "integer", minimum: 0, maximum: 60 };
const VOLUME_SCHEMA = { type: "integer", minimum: 0, maximum: 100 };
const ZOOM_SCHEMA = { type: "number", minimum: 0.1, maximum: 3.0 };

describe("DeclaredSettings numeric schema props", () => {
  it("derives min, max, and step for integer and decimal settings", () => {
    expect(numericInputProps(DURATION_SCHEMA)).toEqual({ min: 0, max: 60, step: 1 });
    expect(numericInputProps(VOLUME_SCHEMA)).toEqual({ min: 0, max: 100, step: 1 });
    expect(numericInputProps(ZOOM_SCHEMA)).toEqual({ min: 0.1, max: 3, step: 0.1 });
    expect(numericInputProps({ type: "number", minimum: 0.05, maximum: 0.95 })).toEqual({ min: 0.05, max: 0.95, step: 0.01 });
    expect(numericInputProps({ type: "number", minimum: 0, maximum: 100 })).toEqual({ min: 0, max: 100, step: "any" });
    expect(numericInputProps({ type: "integer" })).toEqual({ step: 1 });
    expect(numericInputProps({ type: "number" })).toEqual({ step: "any" });
  });

  it("handles exclusive bounds and multipleOf", () => {
    expect(numericInputProps({ type: "integer", exclusiveMinimum: 0, exclusiveMaximum: 10 })).toEqual({ min: 1, max: 9, step: 1 });
    expect(numericInputProps({ type: "integer", minimum: 0, maximum: 60, multipleOf: 5 })).toEqual({ min: 0, max: 60, step: 5 });
    expect(numericInputProps({ type: "number", minimum: 0, maximum: 5, multipleOf: 0.25 })).toEqual({ min: 0, max: 5, step: 0.25 });
    expect(numericInputProps({ type: "number", exclusiveMinimum: 0 })).toEqual({ min: 0, step: "any" });
  });
});

describe("DeclaredSettings numeric validation and draft state", () => {
  it("accepts valid boundary and intermediate decimal values", () => {
    expect(validateNumericSetting("0", DURATION_SCHEMA)).toEqual({ ok: true, value: 0 });
    expect(validateNumericSetting("60", DURATION_SCHEMA)).toEqual({ ok: true, value: 60 });
    const negZero = validateNumericSetting("-0", DURATION_SCHEMA);
    expect(negZero).toEqual({ ok: true, value: 0 });
    if (negZero.ok) expect(Object.is(negZero.value, 0)).toBe(true);

    expect(validateNumericSetting("0.1", ZOOM_SCHEMA)).toEqual({ ok: true, value: 0.1 });
    expect(validateNumericSetting("3.0", ZOOM_SCHEMA)).toEqual({ ok: true, value: 3 });
    expect(validateNumericSetting("1.25", ZOOM_SCHEMA)).toEqual({ ok: true, value: 1.25 });
  });

  it("rejects out-of-range, non-integer, blank, non-finite, and multipleOf violations", () => {
    expect(validateNumericSetting("-9", DURATION_SCHEMA)).toEqual({
      ok: false,
      error: "Must be a whole number between 0 and 60.",
    });
    expect(validateNumericSetting("61", DURATION_SCHEMA)).toEqual({
      ok: false,
      error: "Must be a whole number between 0 and 60.",
    });
    expect(validateNumericSetting("1.5", DURATION_SCHEMA)).toEqual({
      ok: false,
      error: "Must be a whole number.",
    });
    expect(validateNumericSetting("", DURATION_SCHEMA)).toEqual({
      ok: false,
      error: "Must be a whole number between 0 and 60.",
    });
    expect(validateNumericSetting("Infinity", DURATION_SCHEMA)).toEqual({
      ok: false,
      error: "Must be a whole number between 0 and 60.",
    });

    expect(validateNumericSetting("0", ZOOM_SCHEMA)).toEqual({
      ok: false,
      error: "Must be between 0.1 and 3.",
    });
    expect(validateNumericSetting("3.1", ZOOM_SCHEMA)).toEqual({
      ok: false,
      error: "Must be between 0.1 and 3.",
    });
    expect(validateNumericSetting("abc", ZOOM_SCHEMA)).toEqual({
      ok: false,
      error: "Must be between 0.1 and 3.",
    });

    expect(validateNumericSetting("-1", { type: "integer", minimum: 0 })).toEqual({
      ok: false,
      error: "Must be at least 0.",
    });
    expect(validateNumericSetting("11", { type: "integer", maximum: 10 })).toEqual({
      ok: false,
      error: "Must be at most 10.",
    });
    expect(validateNumericSetting("0", { type: "number", exclusiveMinimum: 0 })).toEqual({
      ok: false,
      error: "Must be greater than 0.",
    });
    expect(validateNumericSetting("10", { type: "number", exclusiveMaximum: 10 })).toEqual({
      ok: false,
      error: "Must be less than 10.",
    });
    expect(validateNumericSetting("7", { type: "integer", multipleOf: 5 })).toEqual({
      ok: false,
      error: "Must be a multiple of 5.",
    });
    expect(validateNumericSetting("10", { type: "integer", multipleOf: 5 })).toEqual({ ok: true, value: 10 });
    expect(validateNumericSetting("0.75", { type: "number", multipleOf: 0.25 })).toEqual({ ok: true, value: 0.75 });
    expect(validateNumericSetting("0.3", { type: "number", multipleOf: 0.25 })).toEqual({
      ok: false,
      error: "Must be a multiple of 0.25.",
    });
    // Exact decimal multipleOf without binary float artifacts or epsilon false positives.
    expect(validateNumericSetting("1.2", { type: "number", multipleOf: 0.1 })).toEqual({ ok: true, value: 1.2 });
    expect(validateNumericSetting("0.3", { type: "number", multipleOf: 0.1 })).toEqual({ ok: true, value: 0.3 });
    expect(validateNumericSetting("100000000.3", { type: "number", multipleOf: 0.1 })).toEqual({ ok: true, value: 100000000.3 });
    expect(validateNumericSetting("1e-10", { type: "number", multipleOf: 1 })).toEqual({
      ok: false,
      error: "Must be a multiple of 1.",
    });
    expect(validateNumericSetting("1.0000000005", { type: "number", multipleOf: 1 })).toEqual({
      ok: false,
      error: "Must be a multiple of 1.",
    });
  });

  it("validates string minLength, maxLength, and pattern constraints before committing", () => {
    const labelSchema = { type: "string", minLength: 1, maxLength: 5, pattern: "^[a-z]+$" };
    expect(commitSettingDraft("", "ok", labelSchema)).toEqual({
      state: { draft: "", error: "Cannot be empty." },
    });
    expect(commitSettingDraft("abcdef", "ok", labelSchema)).toEqual({
      state: { draft: "abcdef", error: "Must be at most 5 characters." },
    });
    expect(commitSettingDraft("123", "ok", labelSchema)).toEqual({
      state: { draft: "123", error: "Value does not match the required format." },
    });
    expect(editSettingDraft("123", "Cannot be empty.", "ok", labelSchema)).toEqual({
      draft: "123",
      error: "Cannot be empty.",
    });
    expect(editSettingDraft("abc", "Cannot be empty.", "ok", labelSchema)).toEqual({
      draft: "abc",
      error: null,
    });
    expect(commitSettingDraft("abc", "ok", labelSchema)).toEqual({
      state: { draft: "abc", error: null },
      commitValue: "abc",
    });
  });

  it("blocks invalid commits, commits valid boundary values, and clears errors on valid edit or Escape", () => {
    // Out-of-range commit never emits commitValue (so onChange / settings.write is never invoked).
    const invalid = commitSettingDraft("-9", 0, DURATION_SCHEMA);
    expect(invalid.commitValue).toBeUndefined();
    expect(invalid.state).toEqual({
      draft: "-9",
      error: "Must be a whole number between 0 and 60.",
    });

    // Non-integer commit never emits commitValue.
    const nonInt = commitSettingDraft("1.5", 0, DURATION_SCHEMA);
    expect(nonInt.commitValue).toBeUndefined();
    expect(nonInt.state).toEqual({
      draft: "1.5",
      error: "Must be a whole number.",
    });

    // Intermediate still-invalid edit keeps error; valid edit clears error immediately.
    const stillBad = editSettingDraft("-", invalid.state.error, 0, DURATION_SCHEMA);
    expect(stillBad).toEqual({ draft: "-", error: invalid.state.error });

    const fixed = editSettingDraft("15", invalid.state.error, 0, DURATION_SCHEMA);
    expect(fixed).toEqual({ draft: "15", error: null });

    // Valid edit commits the parsed value.
    const committed = commitSettingDraft("15", 0, DURATION_SCHEMA);
    expect(committed).toEqual({ state: { draft: "15", error: null }, commitValue: 15 });

    // Valid decimal commit (not on 0.1 step) still commits cleanly.
    const decimalCommit = commitSettingDraft("1.25", 1, ZOOM_SCHEMA);
    expect(decimalCommit).toEqual({ state: { draft: "1.25", error: null }, commitValue: 1.25 });

    // Equivalent numeric text does not trigger a redundant write.
    const noopCommit = commitSettingDraft("1.00", 1, ZOOM_SCHEMA);
    expect(noopCommit).toEqual({ state: { draft: "1", error: null } });

    // Escape reverts draft to last saved value and clears error.
    expect(revertSettingDraft(0)).toEqual({ draft: "0", error: null });
  });
});
