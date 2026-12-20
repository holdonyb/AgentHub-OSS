package xin.ifix.agenthub;

import java.net.URI;
import java.net.URISyntaxException;
import java.util.Locale;
import java.util.regex.Pattern;

final class AgentHubHostedUrl {
    static final String ENTRY_MODE_REGISTER = "register";

    private static final Pattern HOSTNAME = Pattern.compile(
        "^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$"
    );
    private static final String[] RESERVED_DOMAINS = { "example.com", "example.net", "example.org" };
    private static final String[] RESERVED_TLDS = { "example", "invalid", "test", "localhost", "local", "internal" };

    private AgentHubHostedUrl() {}

    static String normalize(String value) {
        if (value == null) return null;
        String raw = value.trim();
        if (raw.isEmpty() || !raw.regionMatches(true, 0, "https://", 0, 8)) return null;
        if (raw.indexOf('@') >= 0 || raw.indexOf('?') >= 0 || raw.indexOf('#') >= 0 || raw.indexOf('\\') >= 0) {
            return null;
        }
        URI uri;
        try {
            uri = new URI(raw);
        } catch (URISyntaxException error) {
            return null;
        }
        String host = uri.getHost();
        if (host == null || uri.getRawUserInfo() != null) return null;
        String path = uri.getRawPath();
        if (path != null && !path.isEmpty() && !"/".equals(path)) return null;
        host = host.toLowerCase(Locale.ROOT);
        if (!HOSTNAME.matcher(host).matches() || isReserved(host)) return null;
        int port = uri.getPort();
        if (port > 65535) return null;
        return "https://" + host + (port == -1 || port == 443 ? "" : ":" + port);
    }

    static String entryUrl(String hostedUrl, String mode) {
        return hostedUrl + "/?mode=" + mode;
    }

    private static boolean isReserved(String host) {
        String tld = host.substring(host.lastIndexOf('.') + 1);
        for (String reserved : RESERVED_TLDS) {
            if (reserved.equals(tld)) return true;
        }
        for (String domain : RESERVED_DOMAINS) {
            if (host.equals(domain) || host.endsWith("." + domain)) return true;
        }
        return false;
    }
}
