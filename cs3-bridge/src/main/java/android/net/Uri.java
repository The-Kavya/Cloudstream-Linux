package android.net;

import java.net.URLDecoder;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;

public class Uri {
    private final java.net.URI uri;
    private final String raw;

    private Uri(String raw) {
        this.raw = raw == null ? "" : raw;
        java.net.URI parsed = null;
        try { parsed = java.net.URI.create(this.raw); } catch (Exception ignored) {}
        this.uri = parsed;
    }

    public static Uri parse(String uriString) { return new Uri(uriString); }
    public static String encode(String s) { return s == null ? "" : URLEncoder.encode(s, StandardCharsets.UTF_8); }
    public static String decode(String s) { return s == null ? "" : URLDecoder.decode(s, StandardCharsets.UTF_8); }
    public static Uri withAppendedPath(Uri baseUri, String pathSegment) {
        return baseUri.buildUpon().appendEncodedPath(pathSegment).build();
    }

    public String getHost() { return uri != null ? uri.getHost() : null; }
    public String getScheme() { return uri != null ? uri.getScheme() : null; }
    public int getPort() { return uri != null ? uri.getPort() : -1; }
    public String getAuthority() { return uri != null ? uri.getRawAuthority() : null; }
    public String getPath() { return uri != null ? uri.getPath() : null; }
    public String getEncodedPath() { return uri != null ? uri.getRawPath() : null; }
    public String getQuery() { return uri != null ? uri.getRawQuery() : null; }
    public String getEncodedQuery() { return getQuery(); }
    public String getFragment() { return uri != null ? uri.getFragment() : null; }

    public List<String> getPathSegments() {
        String p = getPath();
        if (p == null || p.isEmpty()) return Collections.emptyList();
        List<String> out = new ArrayList<>();
        for (String seg : p.split("/")) {
            if (!seg.isEmpty()) out.add(seg);
        }
        return out;
    }

    public String getLastPathSegment() {
        List<String> segs = getPathSegments();
        return segs.isEmpty() ? null : segs.get(segs.size() - 1);
    }

    public Set<String> getQueryParameterNames() {
        String q = getQuery();
        if (q == null || q.isEmpty()) return Collections.emptySet();
        Set<String> names = new LinkedHashSet<>();
        for (String pair : q.split("&")) {
            if (pair.isEmpty()) continue;
            int idx = pair.indexOf('=');
            String k = idx >= 0 ? decode(pair.substring(0, idx)) : decode(pair);
            names.add(k);
        }
        return Collections.unmodifiableSet(names);
    }

    public List<String> getQueryParameters(String key) {
        String q = getQuery();
        if (q == null || q.isEmpty()) return Collections.emptyList();
        List<String> out = new ArrayList<>();
        for (String pair : q.split("&")) {
            if (pair.isEmpty()) continue;
            int idx = pair.indexOf('=');
            String k = idx >= 0 ? decode(pair.substring(0, idx)) : decode(pair);
            if (k.equals(key)) out.add(idx >= 0 ? decode(pair.substring(idx + 1)) : "");
        }
        return out;
    }

    public String getQueryParameter(String key) {
        List<String> list = getQueryParameters(key);
        return list.isEmpty() ? null : list.get(0);
    }

    public Builder buildUpon() {
        return new Builder(this);
    }

    public static class Builder {
        private String scheme;
        private String authority;
        private String path = "";
        private final List<String> queryParts = new ArrayList<>();
        private String fragment;

        public Builder() {}

        Builder(Uri u) {
            this.scheme = u.getScheme();
            this.authority = u.getAuthority();
            this.path = u.getEncodedPath() != null ? u.getEncodedPath() : "";
            String q = u.getQuery();
            if (q != null && !q.isEmpty()) {
                this.queryParts.addAll(Arrays.asList(q.split("&")));
            }
            this.fragment = u.getFragment();
        }

        public Builder scheme(String scheme) { this.scheme = scheme; return this; }
        public Builder authority(String authority) { this.authority = authority; return this; }
        public Builder path(String path) { this.path = path == null ? "" : path; return this; }
        public Builder appendPath(String newSegment) {
            if (newSegment == null) return this;
            if (!this.path.endsWith("/")) this.path += "/";
            this.path += encode(newSegment);
            return this;
        }
        public Builder appendEncodedPath(String newSegment) {
            if (newSegment == null) return this;
            if (!this.path.endsWith("/")) this.path += "/";
            this.path += newSegment.replaceFirst("^/+", "");
            return this;
        }
        public Builder appendQueryParameter(String key, String value) {
            queryParts.add(encode(key) + "=" + encode(value));
            return this;
        }
        public Builder clearQuery() { queryParts.clear(); return this; }
        public Builder fragment(String fragment) { this.fragment = fragment; return this; }

        public Uri build() {
            StringBuilder sb = new StringBuilder();
            if (scheme != null && !scheme.isEmpty()) sb.append(scheme).append(":");
            if (authority != null && !authority.isEmpty()) sb.append("//").append(authority);
            sb.append(path);
            if (!queryParts.isEmpty()) sb.append("?").append(String.join("&", queryParts));
            if (fragment != null && !fragment.isEmpty()) sb.append("#").append(fragment);
            return Uri.parse(sb.toString());
        }
    }

    @Override public String toString() { return raw; }
}
