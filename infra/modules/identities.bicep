// One managed identity per service. Each gets only the roles it needs in the
// modules that use it; the database roles are granted in SQL (see infra/README.md).

param location string
param pipelineName string
param chatbotName string
param tags object

resource pipeline 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: pipelineName
  location: location
  tags: tags
}

resource chatbot 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: chatbotName
  location: location
  tags: tags
}

output pipelineId string = pipeline.id
output pipelineName string = pipeline.name
output pipelinePrincipalId string = pipeline.properties.principalId
output pipelineClientId string = pipeline.properties.clientId
output chatbotId string = chatbot.id
output chatbotName string = chatbot.name
output chatbotPrincipalId string = chatbot.properties.principalId
output chatbotClientId string = chatbot.properties.clientId
