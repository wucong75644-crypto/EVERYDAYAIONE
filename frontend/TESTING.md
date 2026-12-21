# 前端测试

依赖和可用脚本查 [package.json](package.json)。在已安装依赖的 frontend 目录使用 `npm run test:run -- src/hooks/handlers/__tests__/messageHandlers.test.tsx` 可单独运行消息处理测试。最终定向验证优先使用 [项目测试记录入口](../docs/development/APPROVED_DELIVERY.md#本地测试记录)。

以下为 Vitest 写法示例，实际装配以 [测试初始化](src/test/setup.ts) 和 [测试工具](src/test/testUtils.tsx) 为准。

### 1. 使用 describe/it 结构

```typescript
describe('ComponentName', () => {
  describe('feature or function', () => {
    it('should do something specific', () => {
      // Test implementation
    });
  });
});
```

### 2. 使用 beforeEach 清理

```typescript
beforeEach(() => {
  vi.clearAllMocks();
});
```

### 3. Mock 外部依赖

```typescript
vi.mock('../../../services/message', () => ({
  sendMessageStream: vi.fn(),
  createMessage: vi.fn(),
}));
```

### 4. 测试异步操作

```typescript
it('should handle async operation', async () => {
  await result.current.someAsyncFunction();

  await waitFor(() => {
    expect(mockFn).toHaveBeenCalled();
  });
});
```

### 5. 测试错误情况

```typescript
it('should handle errors gracefully', async () => {
  vi.mocked(someFunction).mockRejectedValue(new Error('Test error'));

  await result.current.handleFunction();

  expect(onError).toHaveBeenCalled();
});
```

## 测试工具

### 测试 Hooks

```typescript
import { renderHook, waitFor } from '@testing-library/react';

const { result } = renderHook(() => useCustomHook(props));
```

### 测试组件

```typescript
import { render, screen } from '@testing-library/react';

render(<Component />);
expect(screen.getByText('Hello')).toBeInTheDocument();
```

### Mock 数据

使用 `src/test/testUtils.tsx` 中的预定义 mock 数据：

```typescript
import { mockMessage, mockChatModel, mockAsyncFn } from '../test/testUtils';
```

## 故障排查

### 常见问题

1. **测试超时**
   ```typescript
   it('slow test', async () => {
     // ...
   }, 10000); // 增加超时时间到 10 秒
   ```

2. **Mock 不生效**
   ```typescript
   // 确保 mock 在 import 之前
   vi.mock('./module');
   import { function } from './module';
   ```

3. **异步测试不稳定**
   ```typescript
   // 使用 waitFor 等待条件满足
   await waitFor(() => {
     expect(element).toBeVisible();
   }, { timeout: 3000 });
   ```

## 参考资源

- [Vitest 文档](https://vitest.dev/)
- [Testing Library 文档](https://testing-library.com/)
- [Jest DOM 匹配器](https://github.com/testing-library/jest-dom)
