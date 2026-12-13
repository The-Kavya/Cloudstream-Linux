package com.google.gson;

import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Set;

public final class JsonObject extends JsonElement {
    private final LinkedHashMap<String, JsonElement> members = new LinkedHashMap<>();

    public void add(String property, JsonElement value) {
        members.put(property, value == null ? JsonNull.INSTANCE : value);
    }

    public JsonElement remove(String property) { return members.remove(property); }
    public void addProperty(String property, String value) { add(property, value == null ? JsonNull.INSTANCE : new JsonPrimitive(value)); }
    public void addProperty(String property, Number value) { add(property, value == null ? JsonNull.INSTANCE : new JsonPrimitive(value)); }
    public void addProperty(String property, Boolean value) { add(property, value == null ? JsonNull.INSTANCE : new JsonPrimitive(value)); }
    public void addProperty(String property, Character value) { add(property, value == null ? JsonNull.INSTANCE : new JsonPrimitive(value)); }

    public Set<Map.Entry<String, JsonElement>> entrySet() { return members.entrySet(); }
    public Set<String> keySet() { return members.keySet(); }
    public int size() { return members.size(); }
    public boolean isEmpty() { return members.isEmpty(); }
    public boolean has(String memberName) { return members.containsKey(memberName); }
    public JsonElement get(String memberName) { return members.get(memberName); }

    public JsonPrimitive getAsJsonPrimitive(String memberName) {
        JsonElement e = members.get(memberName);
        return e == null ? null : e.getAsJsonPrimitive();
    }

    public JsonArray getAsJsonArray(String memberName) {
        JsonElement e = members.get(memberName);
        return (e == null || e.isJsonNull()) ? null : e.getAsJsonArray();
    }

    public JsonObject getAsJsonObject(String memberName) {
        JsonElement e = members.get(memberName);
        return (e == null || e.isJsonNull()) ? null : e.getAsJsonObject();
    }

    @Override
    public String toString() {
        StringBuilder sb = new StringBuilder("{");
        boolean first = true;
        for (Map.Entry<String, JsonElement> e : members.entrySet()) {
            if (!first) sb.append(",");
            first = false;
            sb.append("\"").append(e.getKey().replace("\\", "\\\\").replace("\"", "\\\"")).append("\":").append(e.getValue());
        }
        return sb.append("}").toString();
    }
}
