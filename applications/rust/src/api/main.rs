#![allow(warnings)]
mod services;
mod setup;
mod types;
mod utils;

#[macro_use]
extern crate tracing;

use aws_config::default_provider::credentials::DefaultCredentialsChain;
use aws_config::default_provider::region::DefaultRegionChain;
use aws_config::provider_config::ProviderConfig;
use aws_config::Region;
use aws_smithy_http_client::tls::rustls_provider::CryptoMode;
use aws_smithy_http_client::{tls, Builder as HttpClientBuilder};
use aws_sdk_dynamodb as ddb;
use rocket::fs::FileServer;
use rocket::{self, routes};
use rocket_prometheus::PrometheusMetrics;
use services::cart::*;
use services::product::*;
use services::ui::*;
use setup::PRODUCT_IMAGES_DIR;

#[rocket::main]
async fn main() -> Result<(), rocket::Error> {
    let mut config;

    // The crypto provider is pinned to ring, so `default-https-client` is off on
    // aws-config and aws-sdk-dynamodb and no client is supplied automatically.
    // Every component that performs HTTP has to be handed this one explicitly:
    // the credentials chain (STS, IMDS) via ProviderConfig, and the SdkConfig
    // the DynamoDB client is built from. Forgetting one still compiles, and
    // fails only at the first request, so they are wired together here.
    let http_client = HttpClientBuilder::new()
        .tls_provider(tls::Provider::rustls(CryptoMode::Ring))
        .build_https();

    let region = DefaultRegionChain::builder()
        .build()
        .region()
        .await
        .unwrap_or(Region::from_static("us-east-1"));

    let creds = DefaultCredentialsChain::builder()
        .configure(
            ProviderConfig::without_region()
                .with_region(Some(region.clone()))
                .with_http_client(http_client.clone()),
        )
        .region(region.clone())
        .build()
        .await;

    config = aws_config::from_env()
        .http_client(http_client.clone())
        .credentials_provider(creds)
        .region(region)
        .load()
        .await;

    let rocket_address = std::env::var("ROCKET_ADDRESS").unwrap_or(String::from("0.0.0.0"));
    let rocket_port = std::env::var("ROCKET_PORT").unwrap_or(String::from("8080"));
    let table_name = std::env::var("TABLE_NAME").unwrap_or(String::from("rust-service-table"));

    let rocket_config = rocket::Config::figment()
        .merge(("address", rocket_address))
        .merge(("port", rocket_port.parse::<u16>().unwrap()))
        .merge(("workers", 4));

    let prometheus = PrometheusMetrics::new();

    // let tracing = init_tracing_subscriber();

    setup::setup(config.clone(), table_name.clone()).await;

    // Serves product images directly from this microservice using Rocket's
    // built-in FileServer (see src/api/setup.rs): real image files live in
    // `static/`, checked into git and baked into the container; anything
    // missing gets a generated placeholder so the catalog is never broken.
    let _ = std::fs::create_dir_all(PRODUCT_IMAGES_DIR);

    let rocket = rocket::custom(rocket_config)
        .manage(ddb::Client::new(&config))
        .manage(table_name)
        .attach(prometheus.clone())
        .mount("/product-images", FileServer::from(PRODUCT_IMAGES_DIR))
        .mount(
            "/",
            routes![
                root,
                create_cart,
                add_to_cart,
                get_cart,
                remove_from_cart,
                get_product,
                get_products,
                get_menu,
                get_page,
                get_pages,
                get_category,
                get_category_products,
                get_categories,
                get_collection
            ],
        )
        .mount("/metrics", prometheus);

    let _rocket = rocket.launch().await?;

    Ok(())
}
