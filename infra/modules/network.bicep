// VNet with three subnets and the private DNS zones the private endpoints use.

param location string
param name string
param addressPrefix string
@description('Used to name the database private DNS zone, which must end in .postgres.database.azure.com.')
param postgresServerName string
param serviceBusPrivate bool
param tags object

var appsPrefix = cidrSubnet(addressPrefix, 23, 0)       // Container Apps environment (needs /23 or larger)
var postgresPrefix = cidrSubnet(addressPrefix, 24, 2)   // delegated to PostgreSQL Flexible Server
var endpointsPrefix = cidrSubnet(addressPrefix, 24, 3)  // private endpoints

resource vnet 'Microsoft.Network/virtualNetworks@2023-09-01' = {
  name: name
  location: location
  tags: tags
  properties: {
    addressSpace: { addressPrefixes: [ addressPrefix ] }
    subnets: [
      {
        name: 'snet-apps'
        properties: {
          addressPrefix: appsPrefix
          delegations: [
            { name: 'apps', properties: { serviceName: 'Microsoft.App/environments' } }
          ]
        }
      }
      {
        name: 'snet-postgres'
        properties: {
          addressPrefix: postgresPrefix
          delegations: [
            { name: 'postgres', properties: { serviceName: 'Microsoft.DBforPostgreSQL/flexibleServers' } }
          ]
        }
      }
      {
        name: 'snet-endpoints'
        properties: {
          addressPrefix: endpointsPrefix
          privateEndpointNetworkPolicies: 'Disabled'
        }
      }
    ]
  }
}

var zoneNames = concat([
  '${postgresServerName}.private.postgres.database.azure.com'
  'privatelink.blob.${environment().suffixes.storage}'
  'privatelink.vaultcore.azure.net'
], serviceBusPrivate ? [ 'privatelink.servicebus.windows.net' ] : [])

resource zones 'Microsoft.Network/privateDnsZones@2020-06-01' = [for z in zoneNames: {
  name: z
  location: 'global'
  tags: tags
}]

resource links 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2020-06-01' = [for (z, i) in zoneNames: {
  parent: zones[i]
  name: '${name}-link'
  location: 'global'
  properties: {
    registrationEnabled: false
    virtualNetwork: { id: vnet.id }
  }
}]

output vnetId string = vnet.id
output appsSubnetId string = vnet.properties.subnets[0].id
output postgresSubnetId string = vnet.properties.subnets[1].id
output privateEndpointSubnetId string = vnet.properties.subnets[2].id
output postgresDnsZoneId string = zones[0].id
output blobDnsZoneId string = zones[1].id
output vaultDnsZoneId string = zones[2].id
output serviceBusDnsZoneId string = serviceBusPrivate ? zones[3].id : ''
