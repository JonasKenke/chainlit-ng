// Must stay in sync with the fixture thread ids in main.py.
export const THREAD_1_ID = '11111111-1111-4111-8111-111111111111';
export const THREAD_2_ID = '22222222-2222-4222-8222-222222222222';

export const threadIdSelector = (id: string) => `#thread-${id}`;
export const threadPath = (id: string) => `/thread/${id}`;
