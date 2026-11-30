//go:build tools

// This file pins code-generation tools so go mod tracks them as dependencies.
package tools

import _ "k8s.io/code-generator"
