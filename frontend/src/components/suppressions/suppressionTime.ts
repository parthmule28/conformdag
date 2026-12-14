const ISO_DATE_TIME =
  /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(\.\d+)?)?(Z|[+-]\d{2}:\d{2})?$/;

/** Reads suppression API timestamps without applying the browser's local timezone. */
export function parseSuppressionTimestamp(value: string): Date | null {
  const match = ISO_DATE_TIME.exec(value);
  if (match === null) {
    return null;
  }

  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const hour = Number(match[4]);
  const minute = Number(match[5]);
  const second = Number(match[6] ?? "0");
  const wallTime = new Date(0);
  wallTime.setUTCFullYear(year, month - 1, day);
  wallTime.setUTCHours(hour, minute, second, 0);
  if (
    wallTime.getUTCFullYear() !== year ||
    wallTime.getUTCMonth() !== month - 1 ||
    wallTime.getUTCDate() !== day ||
    wallTime.getUTCHours() !== hour ||
    wallTime.getUTCMinutes() !== minute ||
    wallTime.getUTCSeconds() !== second
  ) {
    return null;
  }

  const hasOffset = match[8] !== undefined;
  const parsed = new Date(hasOffset ? value : `${value}Z`);
  return Number.isNaN(parsed.getTime()) ? null : parsed;
}

/** Formats a valid suppression timestamp in UTC, preserving malformed input for diagnosis. */
export function formatSuppressionTimestamp(value: string): string {
  const parsed = parseSuppressionTimestamp(value);
  if (parsed === null) {
    return value;
  }
  const text = parsed.toISOString();
  return `${text.slice(0, 10)} ${text.slice(11, 16)} UTC`;
}
