import { configDefaults, defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    testTimeout: 15_000,
    exclude: [...configDefaults.exclude, "**/dist/**", "e2e/**"],
  },
});
