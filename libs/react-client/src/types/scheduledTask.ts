export interface IScheduledTask {
  id: string;
  userId: string;
  userIdentifier: string;
  prompt: string;
  chatProfile: string | null;
  model?: string | null;
  cron: string;
  timezone: string;
  enabled: boolean;
  afterHooks: string[];
  afterHookInputs?: Record<string, Record<string, ScheduledHookInputValue>>;
  nextRunAt: string;
  manualRunRequestedAt: string | null;
  lastRunAt: string | null;
  lastStatus: string | null;
  lastError: string | null;
  lastThreadId: string | null;
  leaseId: string | null;
  leaseUntil: string | null;
  createdAt: string;
  updatedAt: string;
}

export type ScheduledHookInputValue = string | number | boolean;

export interface IScheduledTaskHookInput {
  name: string;
  label: string;
  type: 'text' | 'email' | 'number' | 'boolean' | 'select';
  required?: boolean;
  description?: string;
  default?: ScheduledHookInputValue | null;
  options?: string[];
}

export interface IScheduledTaskHook {
  name: string;
  default: boolean;
  inputs?: IScheduledTaskHookInput[];
}

export interface IScheduledTaskPayload {
  prompt: string;
  chatProfile?: string | null;
  model?: string | null;
  cron: string;
  timezone: string;
  enabled?: boolean;
  afterHooks?: string[];
  afterHookInputs?: Record<string, Record<string, ScheduledHookInputValue>>;
}

export interface IScheduledTaskUpdate {
  prompt?: string;
  chatProfile?: string | null;
  model?: string | null;
  cron?: string;
  timezone?: string;
  enabled?: boolean;
  afterHooks?: string[];
  afterHookInputs?: Record<string, Record<string, ScheduledHookInputValue>>;
}
