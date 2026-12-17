import { DurationPipe, formatDuration } from './duration.pipe';

describe('DurationPipe', () => {
  const pipe = new DurationPipe();

  it('formats minutes and seconds', () => {
    expect(pipe.transform(0)).toBe('0:00');
    expect(pipe.transform(5)).toBe('0:05');
    expect(pipe.transform(65)).toBe('1:05');
    expect(pipe.transform(3599)).toBe('59:59');
  });

  it('adds hours from an hour up', () => {
    expect(pipe.transform(3600)).toBe('1:00:00');
    expect(pipe.transform(3725)).toBe('1:02:05');
    expect(pipe.transform(36000)).toBe('10:00:00');
  });

  it('rounds fractional seconds', () => {
    expect(pipe.transform(61.4)).toBe('1:01');
    expect(pipe.transform(59.6)).toBe('1:00');
  });

  it('returns an empty string for unknown or invalid values', () => {
    expect(pipe.transform(null)).toBe('');
    expect(pipe.transform(undefined)).toBe('');
    expect(pipe.transform(Number.NaN)).toBe('');
    expect(pipe.transform(Number.POSITIVE_INFINITY)).toBe('');
    expect(pipe.transform(-1)).toBe('');
  });

  it('matches the exported helper', () => {
    expect(formatDuration(3725)).toBe(pipe.transform(3725));
  });
});
