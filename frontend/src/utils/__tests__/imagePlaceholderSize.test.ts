import { describe, expect, it } from 'vitest';
import { getImagePlaceholderSize, getImagePlaceholderSizeFromDimensions } from '../settingsStorage';

describe('generated and redisplayed image thumbnail sizes', () => {
  it.each([
    ['1:1', 1024, 1024], ['16:9', 1920, 1080], ['9:16', 1080, 1920],
    ['3:4', 768, 1024], ['4:3', 1024, 768],
  ] as const)('%s uses the same rounded dimensions in both media paths', (ratio, width, height) => {
    expect(getImagePlaceholderSizeFromDimensions(width, height)).toEqual(getImagePlaceholderSize(ratio));
  });
  it('uses the normal square thumbnail when dimensions are absent', () => {
    expect(getImagePlaceholderSizeFromDimensions()).toEqual({ width: 180, height: 180 });
  });
});
