package xin.ifix.agenthub;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNull;

import org.junit.Test;

public class AgentHubHostedUrlTest {

    @Test
    public void normalizesTrustedHostedOrigins() {
        assertEquals("https://cloud.agenthub-fixture.dev", AgentHubHostedUrl.normalize("https://cloud.agenthub-fixture.dev"));
        assertEquals("https://cloud.agenthub-fixture.dev", AgentHubHostedUrl.normalize(" https://cloud.agenthub-fixture.dev/ "));
        assertEquals("https://cloud.agenthub-fixture.dev", AgentHubHostedUrl.normalize("https://Cloud.AgentHub-Fixture.Dev"));
        assertEquals("https://cloud.agenthub-fixture.dev", AgentHubHostedUrl.normalize("HTTPS://cloud.agenthub-fixture.dev"));
        assertEquals("https://cloud.agenthub-fixture.dev", AgentHubHostedUrl.normalize("https://cloud.agenthub-fixture.dev:443"));
        assertEquals("https://cloud.agenthub-fixture.dev:8443", AgentHubHostedUrl.normalize("https://cloud.agenthub-fixture.dev:8443/"));
        assertEquals("https://console.team.agenthub-fixture.dev", AgentHubHostedUrl.normalize("https://console.team.agenthub-fixture.dev"));
    }

    @Test
    public void shipsNoDefaultWhenTheBuildEmbedsNothing() {
        assertNull(AgentHubHostedUrl.normalize(null));
        assertNull(AgentHubHostedUrl.normalize(""));
        assertNull(AgentHubHostedUrl.normalize("   "));
    }

    @Test
    public void rejectsAnythingThatIsNotABarePublicHttpsOrigin() {
        String[] rejected = {
            "not a url",
            "cloud.agenthub-fixture.dev",
            "https:cloud.agenthub-fixture.dev",
            "http://cloud.agenthub-fixture.dev",
            "ftp://cloud.agenthub-fixture.dev",
            "javascript:alert(1)",
            "https://user:secret@cloud.agenthub-fixture.dev",
            "https://user@cloud.agenthub-fixture.dev",
            "https://cloud.agenthub-fixture.dev/console",
            "https://cloud.agenthub-fixture.dev/?mode=register",
            "https://cloud.agenthub-fixture.dev?token=secret",
            "https://cloud.agenthub-fixture.dev#welcome",
            "https://localhost",
            "https://agenthub",
            "https://127.0.0.1",
            "https://192.168.1.8:8443",
            "https://[::1]",
        };
        for (String value : rejected) {
            assertNull(value, AgentHubHostedUrl.normalize(value));
        }
    }

    @Test
    public void rejectsReservedExampleTestAndLocalOnlyDomains() {
        String[] reserved = {
            "https://agenthub.example.com",
            "https://example.org",
            "https://console.example.net",
            "https://agenthub.test",
            "https://agenthub.example",
            "https://agenthub.invalid",
            "https://agenthub.localhost",
            "https://agenthub.local",
            "https://agenthub.internal",
        };
        for (String value : reserved) {
            assertNull(value, AgentHubHostedUrl.normalize(value));
        }
    }

    @Test
    public void handsTheConsoleOnlyAPublicEntryHint() {
        assertEquals(
            "https://cloud.agenthub-fixture.dev/?mode=register",
            AgentHubHostedUrl.entryUrl("https://cloud.agenthub-fixture.dev", AgentHubHostedUrl.ENTRY_MODE_REGISTER)
        );
    }
}
