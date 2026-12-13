# Community Modules

Community-built modules plug into the same public contracts and extension points as official modules. Until the online Community directory launches, this page lists community modules and their authors in one place.

## Installing a community module

1. Download the module repository as a `.zip` archive (or clone it locally).
2. In TALYX, open **Community › Installed › Install from file…** and select the `.zip` or folder.
3. If the module requires an API key, enter it in the corresponding settings page (for `market.data_source` modules, open **Market › Sources**).

## Market data sources

| Module | Author | Description | Credentials | License |
| --- | --- | --- | --- | --- |
| [AssetFeed](https://github.com/assetfeed/talyx-market-data) | [@angelina-martynova](https://github.com/angelina-martynova) | Daily crypto and US stock mentions and sentiment bars (`ASSETFEED:<SYMBOL>`). | Own AssetFeed API key | MIT |

## Listing your module

Built a module or data source for TalyxTerminal? Open a pull request adding a row to this page.

- **Open source:** public repository with a clear license.
- **Ready to install:** loads cleanly in the current TalyxTerminal release via **Community › Installed › Install from file…** (see the [Module Development Guide](developer-guide.md)).
- **Clear disclosures:** note any required account, API key, or paid plan.

> Community modules are independently developed and maintained by their respective authors. Review third-party code and upstream data-source terms before installing.
