package com.google.gson;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.Reader;
import java.util.Iterator;
import java.util.Map;

public class JsonParser {
    private static final ObjectMapper MAPPER = new ObjectMapper();

    @Deprecated
    public JsonParser() {}

    public static JsonElement parseString(String json) {
        if (json == null || json.isBlank()) return JsonNull.INSTANCE;
        try {
            JsonNode node = MAPPER.readTree(json);
            return fromJackson(node);
        } catch (Exception e) {
            throw new JsonSyntaxException(e);
        }
    }

    public static JsonElement parseReader(Reader reader) {
        try {
            JsonNode node = MAPPER.readTree(reader);
            return fromJackson(node);
        } catch (Exception e) {
            throw new JsonIOException(e);
        }
    }

    @Deprecated
    public JsonElement parse(String json) { return parseString(json); }

    @Deprecated
    public JsonElement parse(Reader json) { return parseReader(json); }

    static JsonElement fromJackson(JsonNode node) {
        if (node == null || node.isNull() || node.isMissingNode()) return JsonNull.INSTANCE;
        if (node.isObject()) {
            JsonObject obj = new JsonObject();
            Iterator<Map.Entry<String, JsonNode>> it = node.fields();
            while (it.hasNext()) {
                Map.Entry<String, JsonNode> e = it.next();
                obj.add(e.getKey(), fromJackson(e.getValue()));
            }
            return obj;
        }
        if (node.isArray()) {
            JsonArray arr = new JsonArray();
            for (JsonNode n : node) arr.add(fromJackson(n));
            return arr;
        }
        if (node.isBoolean()) return new JsonPrimitive(node.asBoolean());
        if (node.isNumber()) return new JsonPrimitive(node.numberValue());
        return new JsonPrimitive(node.asText());
    }
}
