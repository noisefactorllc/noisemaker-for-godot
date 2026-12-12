#version 450
layout(location = 0) in vec3 v_normal;
layout(location = 1) in vec3 v_view_dir;
layout(location = 0) out vec4 fragColor;

void main() {
	vec3 normal = normalize(v_normal);
	vec3 light_dir = dot(lightDirection, lightDirection) > 0.000001
		? normalize(lightDirection)
		: vec3(0.0, 1.0, 0.0);
	// View direction from the program camera (pointing toward the camera)
	vec3 view_dir = normalize(v_view_dir);
	vec3 ambient = ambientColor * meshColor;
	float diffuse_factor = max(dot(normal, light_dir), 0.0);
	vec3 diffuse = diffuseColor * diffuse_factor * meshColor * diffuseIntensity;
	vec3 half_vec = light_dir + view_dir;
	float specular_factor = 0.0;
	if (dot(half_vec, half_vec) > 0.000001) {
		float spec_angle = max(dot(normalize(half_vec), normal), 0.0);
		specular_factor = spec_angle > 0.0 ? pow(spec_angle, shininess) : 0.0;
	}
	vec3 specular = specularColor * specular_factor * specularIntensity;
	float rim_base = max(1.0 - max(dot(normal, view_dir), 0.0), 0.0);
	float rim = rim_base > 0.0 ? pow(rim_base, rimPower) : 0.0;
	vec3 color = ambient + diffuse + specular + vec3(rim) * rimIntensity;
	if (int(wireframe) == 1) {
		vec3 normal_dx = dFdx(v_normal);
		vec3 normal_dy = dFdy(v_normal);
		if (length(normal_dx) + length(normal_dy) < 0.1) {
			discard;
		}
		color = meshColor;
	}
	fragColor = vec4(pow(max(color, vec3(0.0)), vec3(1.0 / 2.2)), 1.0);
}
