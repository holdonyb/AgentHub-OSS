import fixtures from '../../../../packages/client-core/hosted-app-url.fixtures.json';
import { hostedConsoleEntryUrl, readHostedAppUrl, resolveHostedAppUrl } from './hostedDistribution';

jest.mock('expo-constants', () => ({
  expoConfig: { version: '1.4.1', extra: { agenthub: { hostedAppUrl: 'https://cloud.agenthub-fixture.dev' } } },
}));

const accepted = fixtures.accepted as Array<[string, string]>;
const rejected = fixtures.rejected as Array<[string, string]>;

describe('native hosted distribution', () => {
  it('reads the hosted app URL embedded in the Expo config at release time', () => {
    expect(resolveHostedAppUrl()).toBe('https://cloud.agenthub-fixture.dev');
  });

  it.each(accepted)('trusts %j as %s, matching the shared release contract', (input, expected) => {
    expect(readHostedAppUrl({ agenthub: { hostedAppUrl: input } })).toBe(expected);
  });

  it.each(rejected)('ignores %j (%s), matching the shared release contract', (input) => {
    expect(readHostedAppUrl({ agenthub: { hostedAppUrl: input } })).toBeNull();
  });

  it('ships no hosted default when the build did not embed one', () => {
    expect(readHostedAppUrl(undefined)).toBeNull();
    expect(readHostedAppUrl(null)).toBeNull();
    expect(readHostedAppUrl({})).toBeNull();
    expect(readHostedAppUrl({ eas: { projectId: 'self-host-project' } })).toBeNull();
    expect(readHostedAppUrl({ agenthub: 'https://cloud.agenthub-fixture.dev' })).toBeNull();
    expect(readHostedAppUrl({ agenthub: { hostedAppUrl: 42 } })).toBeNull();
  });

  it('hands the browser only a public entry hint, never account data', () => {
    expect(hostedConsoleEntryUrl('https://cloud.agenthub-fixture.dev', 'login')).toBe('https://cloud.agenthub-fixture.dev/?mode=login');
    expect(hostedConsoleEntryUrl('https://cloud.agenthub-fixture.dev', 'register')).toBe(
      'https://cloud.agenthub-fixture.dev/?mode=register',
    );
  });
});
