import * as matchers from '@testing-library/jest-dom/matchers';
import { cleanup, configure } from '@testing-library/react';
import { afterEach, expect } from 'vitest';

expect.extend(matchers);
configure({ asyncUtilTimeout: 5000 });

afterEach(() => cleanup());
